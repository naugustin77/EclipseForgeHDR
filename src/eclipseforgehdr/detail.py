"""Detail-extraction layers: photon-noise-adaptive MGN, robust FNRGF,
inner corona (raw + denoised), prominences, earthshine."""
from __future__ import annotations
import os, json
import numpy as np
from scipy import ndimage
from .parallel import gaussian_filter as _pgauss   # scipy's, on several threads


from .nafe import nafe_vn

NAFE_BUILD = False     # 2026-10-08: NAFE removed (blobs with Denoise Off); True builds it again


class _NafeOff(Exception):
    pass


# NAFE-VN defaults. w and gamma are the published working values -- Habbal,
# Druckmuller 2013 (ApJS 207:25) and Druckmuller & Druckmullerova 2014 (LNCS
# 8466 p.262). Published working values, now checked against both primaries:
# w in <0.05, 0.3> with 0.2 used throughout their figures, and sigma in
# <2 sigma_A, 12 sigma_A> -- rather than values guessed here. sigma is in units of
# the noise sigma_A and is set adaptively per level. The rest measured on the
# reference set:
#  * eps 0.05 (in rank units) recovers most of the near-limb contrast the
#    unrestricted filter loses -- near/far detail ratio 0.22 -> 0.34 -- while
#    a wider window falls back towards no restriction at all.
#  * K 64 with a Gaussian membership 1.5 bins wide keeps the cumulative
#    histogram smooth; a narrower membership prints concentric contour rings.
NAFE_K = 128          # histogram levels. NOT A PAPER VALUE -- both papers bin
                      # NOTHING: their histogram runs over the actual discrete
                      # pixel values through a Kronecker delta (2014 eq. 6), on
                      # 14-bit AIA data, i.e. 16384 levels. Our own sweep is the
                      # only justification: 64 measurably cost corona contrast.
                      # (The "several thousand discrete pixel values" line this
                      # once leaned on is real -- 2013 p.2, 2014 p.265 -- but it
                      # argues the CONTINUOUS approximation is safe, which is an
                      # argument for many levels, not for 128.)
                      # 0.23.9 recipes 1-3 used 512 with the flattened input and
                      # a corona-scaled axis (NAFE_K_LF); recipe 4 is back to
                      # 0.23.8's input and this value -- see LAYER_BUILD.
NAFE_K_LF = 512       # levels for the ECLIPSEFORGE_NAFE_INPUT=lf variant
NAFE_W = 0.2          # the paper's eq.2 weight; the stored layer is E, so this
                      # is unused here -- nafeMix in render.py is the live w
NAFE_GAMMA = 2.4      # DEAD: only used on nafe_vn's combine=True branch, and the
                      # pipeline always calls combine=False. Left for the day
                      # that branch is used; changing it does nothing today.
NAFE_EPS = 0.10       # value window, in LEVEL units (nafe.py builds a linear
                      # level axis, not a rank axis -- the old "rank units" here
                      # was wrong and contradicted nafe.py's own docstring).
                      # The restriction is CRISP 0/1 (2014 eq. 12), which is what
                      # nafe.py implements. NO NUMERIC VALUE IS PUBLISHED: "The
                      # value of eps must be found experimentally" (2014 p.268).
                      # The paper does support the two failure DIRECTIONS our
                      # sweep found -- too small "cause image fragmentation into
                      # small areas with very high contrast features", too large
                      # "will result in ... nearly identical" to the unrestricted
                      # filter -- but the number 0.10 is ours. Swept on the reference set:
                      # 0.02 prints concentric rings (the paper's "fragmentation"),
                      # 0.05 gave high-pass 0.076, 0.10 gives 0.109 at the same
                      # agreement with FNRGF (0.711 -> 0.721), and past 0.15 the
                      # curve is flat and the extra is noise.
NAFE_NOISE_MULT = 4.0 # the paper's sigma in units of sigma_A; their range is 2..12
# THE NEIGHBOURHOOD SIGMA, AND A BUG THAT TURNED OUT TO BE THE GOOD SETTING.
#
# This was 0.13 and the call site divided it by NAFE_GRID before passing it --
# and nafe_vn() then divides by `grid` AGAIN to reach its decimated working
# grid (nafe.py, `ssp = max(sigma_sp / q, 0.7)`). So the neighbourhood actually
# applied was 0.13 R / 8 = 0.016 R: on the reference frame, 10 px where the
# constant, the docstring and the run report all said 80 px.
#
# Correcting it to a true 0.13 R measures much BETTER and looks worse. Scored
# on the reference bracket as amp*coh:
#
#     shell          as shipped (0.016 R)   "fixed" (0.13 R)
#     1.05-1.30 R    0.194 (coh 0.97)       0.939 (coh 0.99)
#     1.30-1.80 R    0.126 (coh 0.86)       0.430 (coh 0.96)
#     1.80-2.60 R    0.079 (coh 0.53)       0.135 (coh 0.75)
#
# Nearly five times the score at the limb -- and side by side the 0.13 R layer
# is blobby and lobed where the 0.016 R one is filamentary. Same lesson as the
# and the same lesson as the scale ladder: amp*coh rewards large coherent
# structure and cannot see "delicate". The picture decides.
#
# So the double division is removed and the CONSTANT is restated as what was
# always actually running. Behaviour is unchanged; the number now means what it
# says, and the run report stops lying about it. The old sweep that reported
# this "flat from 0.06 R to 0.51 R" ran through the bug, so it really swept
# 0.0075 R to 0.064 R -- 0.13 R was never tested until now.
NAFE_NEIGH_R = 0.016  # neighbourhood sigma as a fraction of the lunar radius.
                      # Measured flat from 0.06 R to 0.51 R, so this is not
                      # critical -- but it has to scale with the disc, or the
                      # neighbourhood means something different on every camera.
NAFE_GRID = 8
# NAFE is the one detail layer that takes no geometry -- it ranks each pixel
# against a neighbourhood restricted in VALUE, so a bad limb fit cannot hurt it.
# That also meant it was the only layer whose input still carried the corona's
# whole radial envelope, and it paid for that twice: 60% of its output range
# went on a large-scale gradient rather than on structure, and the steep falloff
# just outside the limb drove the equalisation into a dark ring.
#
# The envelope is removed with a plain Gaussian high-pass, which needs no circle
# and no limb. Measured on the reference stack against both the shipped version
# and the fitted radial profile MGN uses (which does need the limb, and puts a
# wedge on the disc where it extrapolates inward):
#
#                      large-scale   detail 1.05-1.5 R   ripple outside the mask
#   as shipped            68.3%          0.0611                0.3451
#   fitted radial profile  5.4%          0.1328                0.2543
#   Gaussian, 0.08 R       3.6%          0.1360                0.1210
#
# So the geometry-free option is also the better one on every count: 2.2x the
# near-limb detail and 2.9x less ripple where the ring used to be. Sigma was
# swept over 0.08-0.35 R; smaller is better near the limb and the far field is
# flat across the range. Tied to R, so it means the same on any focal length.
#
# ...but that ring was reduced, not removed, and 0.14.4 got a render showing a
# thick black annulus hugging the disc where FNRGF was clean. The measurement
# above missed it because "ripple" was an RMS, and a broad smooth depression
# barely moves an RMS. It is plainly visible as the MEAN of the layer per radial
# ring, which is how it is measured now.
#
# The cause is the kernel, not the idea. A symmetric Gaussian mean is a bad
# background estimate beside a huge dark hole: near the limb the mean is dragged
# down by the disc, so L - mean overshoots bright at the limb and undershoots
# dark just outside it, ~2 sigma wide -- an unsharp halo, 100 px of black on a
# 622 px disc. The fix is to build the mean by NORMALIZED CONVOLUTION over
# non-disc pixels only, exactly as MGN already does. Measured on a synthetic
# corona carrying a KNOWN fine modulation, so "detail" is a correlation with the
# truth rather than a variance that the artifact itself inflates:
#
#                       ring depth   correlation with the true structure
#   plain Gaussian        0.1684                  0.468
#   normalized conv.      0.0713                  0.814
#
# Two other candidates did better still on a perfect limb fit -- subtracting the
# Fourier radial background reached 0.0047 and 0.938 -- but they need a centre
# and a radius, and with the centre 0.05 R out that option is WORSE than the
# plain Gaussian (0.2267 / 0.542): it manufactures its own artifact. Normalized
# convolution needs only the disc mask, which the renderer already uses to fill
# the disc, so it adds no dependency that is not already there -- and it
# degrades gently: with the centre 0.10 R out it still scores 0.1135 / 0.731,
# better than the plain Gaussian with a perfect fit.
#
# Sigma is left at 0.08 R deliberately. Re-swept with the disc excluded, 0.15 R
# measured a little better (0.0576 / 0.863), but the sigma choice interacts with
# the real scale of coronal structure, which a synthetic of azimuthal cosines
# does not faithfully represent; the kernel correction does not. One change,
# and the sweep is worth repeating on real data.
# FNRGF: three published behaviours that were implemented and unreachable until
# 0.23.2. Each was then MEASURED on the reference bracket, and the measurements
# disagree with the literature on one of them. Defaults follow the measurement.
#
# THE RING ARTIFACT the first two address is described by the filter's own
# author -- thesis p.81, rings "like on a gramophone disk", caused by impulse
# noise or by "a very high-contrast structure such as a prominence" corrupting
# one ring's polynomial and not its neighbour's.
#
# HOW IT WAS MEASURED: the median of the layer around each inner ring over
# corona pixels, prominence pixels and a 25 px collar excluded from the
# MEASUREMENT in every variant so all are scored on identical pixels. FNRGF
# normalises each ring to zero mean, so a ring's median should sit near zero; a
# prominence pulls the fitted mean up over the whole circle and pushes the
# corona's median down. The gap between rings that carry a prominence and rings
# that do not is therefore the artifact, in the layer's own units:
#
#     shipped 0.23.1      0.0009
#     prominence mask     0.0005     <- halved
#     impulse median      0.0008     <- nothing
#     both                0.0006
#
FNRGF_IMPULSE = 0     # OFF, against the literature, on measurement.
                      # An azimuthal median over the ring samples (fit only).
                      # Thesis p.86 medians the whole input before FNRGF in both
                      # space-based examples. Here it buys nothing -- 0.0009 to
                      # 0.0008 on the gap above -- because the master is already
                      # hot-pixel-repaired (1848 photosites on the reference
                      # bracket) and denoised by the time this runs, so there is
                      # no impulse left to remove. And it is NOT free: it moved
                      # the layer by 29% rms. At na = 1440 on a 3900 px
                      # circumference the samples are 2.7 px apart, so a
                      # 3-sample median spans 8 px of arc on an image that
                      # resolves to 1.4 px -- it is smoothing real azimuthal
                      # structure out of the background model. A large change
                      # with no measurable benefit is a cost, so it ships off.
                      # Kept as a parameter for data that IS impulse-dirty,
                      # which is the case the thesis is describing.
FNRGF_NOISE_FRAC = 0.10   # ON. sqrt(Vn) as a fraction of the measured
                      # outer-field residual (thesis eqs. 6.11-6.13; her band is
                      # 10-15%). 0.23.9 recipes 1-3 used 2.0, which cut the
                      # layer's amplitude to 0.57 at 3-4 R. That is not a noise
                      # filter: Vn is added to the variance of every segment, so
                      # it lowers structure and noise alike -- and the outer
                      # corona's structure is real at 64-256 px out to 4 R
                      # (along-ray coherence 0.42-0.95 on the reference set).
                      # Verdict: "FNRGF lost contrast". Back to 0.10 in recipe 4;
                      # ECLIPSEFORGE_FNRGF_VN overrides. 0 disables it.
NAFE_FLATTEN_R = 0.08
NAFE_TAIL = 0.10      # LAYER_BUILD 11: the 0.1 % beyond each end of the level axis is
                      # rolled (tanh) into this extra fraction of it instead of clipped

# --- 0.23.9: what the detail layers do about NOISE, measured ----------------
# On the reference stack, per band and per radius, the ratio of
# spectral power in radial streaks to power in tangential arcs (isotropic
# noise gives 1, coronal structure is radial and gives >> 1):
#
#     r/R    2-4px   4-8px   8-16px  16-32px  32-64px
#     1.40    1.01    0.97    1.04     3.68     7.28
#     1.80    1.01    0.99    0.95     1.78    19.06
#     2.40    1.01    0.97    0.99     1.12     3.67
#     3.20    0.99    1.03    1.01     1.01     1.01
#
# Below 16 px this stack carries NO coherent structure at any radius; beyond
# 2.4 R nothing below 32 px; beyond 3 R nothing at all up to 64 px. That is
# the signal-to-noise of ~40 frames through a 95 mm aperture, and no filter
# changes it. What a filter can do is stop presenting that noise as detail:
#
#  * MGN band-limits its coarse terms. Morgan & Druckmuller's term at scale w
#    is (I - B_w) / S_w, and I - B_w carries every pixel of noise whatever w
#    is, so all six terms pass the same grain and the layer is grainy at every
#    radius. From MGN_BANDLIMIT_MIN_R up, the residual is taken from the image
#    pre-blurred at MGN_BANDLIMIT x the scale: each scale sees its own band.
#    Reference set, grain (sub-3 px rms) / mid-band (3-12 px rms):
#        1.1-1.5 R   0.0180/0.0318  ->  0.0124/0.0287
#        1.5-2 R     0.0093/0.0147  ->  0.0049/0.0117
#        3-4 R       0.0125/0.0063  ->  0.0062/0.0035
#    Structure at 1.1-1.5 R within 10%, grain down a third to a half.
#  * MGN fades its fine scales with radius (MGN_FADE), following the table:
#    scales under 4 px go from 1.3 to 2.5 R, under 8 px from 1.6 to 3 R, under
#    16 px from 2 to 4 R, 16 px and up never (recipe 2 measures these ends on
#    the stack itself, see structure_extent). A faded term contributes
#    nothing, so the layer tapers. Outer grain 0.0125 -> 0.0004; nothing
#    inside 1.3 R moves.
#  * FNRGF and the tangential filter take their input through a radius-growing
#    isotropic blur (OUTER_BLUR_R at OUTER_BLUR_RANGE[1], zero inside
#    OUTER_BLUR_RANGE[0]). Isotropic on purpose: a first version smoothed along
#    the radius only, and MGN turned the smoothed noise into radial streaks
#    that were not there. FNRGF grain 1.5-2 R 0.018 -> 0.008, 3-4 R 0.40 -> 0.02.
#  * NAFE's level axis is the corona's own range (see build_layers); the old
#    axis was set by the limb residual and left the noise adaptivity inert.
# All are lab constants with environment overrides for A/B runs; a layer-only
# rebuild (LAYER_BUILD) applies them to a cached stack without re-stacking.
#
# RECIPE 4 SWITCHES ALL OF THE ABOVE OFF, after the visual verdict on recipe 3:
# outer corona washed out, inner not sharp beyond a small radius, FNRGF flat,
# MGN empty past a small radius. A second, independent test -- along-ray
# coherence: average the band-passed image over 32-64 px of radius and
# correlate adjacent segments (noise -> 0, rays -> 1), layerlab/ray_coherence.py
# -- agrees with the table above that 2-16 px carries nothing coherent at
# 1.3-4 R (corr 0.01-0.06). But it also shows what the recipes cut that WAS
# real:
#
#     r/R     16-32px  32-64px  64-128px  128-256px    (corr, 64 px segments)
#     1.6      0.34     0.27     0.69      0.78
#     2.4      0.08     0.56     0.75      0.95
#     3.2      0.09     0.15     0.75      0.95
#     4.0      0.00     0.02     0.42      0.83
#
#  * the fade mapped an MGN scale sigma to the period band sigma..2 sigma. A
#    Gaussian high-pass at sigma passes periods up to ~5 sigma, so the 5 and
#    9.9 px terms carry the 16-32 px band, coherent to 2.4 R -- fading them
#    from 1.3 and 2.0 R cut it ("not sharp beyond a small radius");
#  * the band-limit pre-blurred the 19.9 and 39.8 px terms at 5 and 10 px,
#    which takes 11-38% off 64 px periods;
#  * the FNRGF noise dose lowered the whole outer field, structure included;
#  * NAFE's fade followed the 16-32 px band, but NAFE carries every scale, so
#    it removed the 64-256 px streamers beyond 2.9 R with the noise.
# The table above (structure_extent) never looked past 64 px, which is where
# the outer corona is. Kept, with the fade and the blur, behind their
# switches: ECLIPSEFORGE_MGN_BL=0.25 ECLIPSEFORGE_MGN_FADE=1
# ECLIPSEFORGE_OUTER_BLUR=0.006 ECLIPSEFORGE_FNRGF_VN=2 ECLIPSEFORGE_NAFE_INPUT=lf
# reproduce recipe 3.
MGN_BANDLIMIT = 0.0         # pre-blur sigma as a fraction of the scale; 0 = off (recipe 4)
MGN_BANDLIMIT_MIN_R = 0.013 # scales from here up are band-limited (8 px at R=618)
MGN_FADE = False            # fade fine scales with radius (recipe 4: off)
OUTER_BLUR_R = 0.0          # recipe 4: off; 0.006 in recipes 1-3. FNRGF/tangential input blur sigma at OUTER_BLUR_RANGE[1], in R (3.7 px at R=618)
OUTER_BLUR_RANGE = (1.3, 3.0)
NAFE_INPUT = "flatten"      # "flatten" = 0.23.8's input (recipe 4); "lf" = recipes 1-3
PROM_FEATHER_PX = 4.0       # 0.23.11 lab: soft edge on MGN's prominence holes, see _prom_feather
ALONG_SIGMA_R = 0.0         # along-filament smoothing OFF (build 29, 2026-10-12): its coherence gate left a patchwork of radially smeared streaks and raw-noise patches in MGN (gate vs MGN fine-scale std r = -0.96, one test set); grain goes at the end with NXT. Was 0.010 R (builds 13-28)
MGN_LIMB_M0 = (20.0, 40.0)  # build 29: the ring-average residual of the flattened log luminance is removed within 20 px of the limb mask, fading out by 40 px (see build_layers); None = off
LAYER_BUILD = 39            # 39 = the filament layer's radial profile past the frame edge carried on per sector (no ring at the Sun's distance to the nearest edge on a tightly framed test set, 2026-11-12). 38 = rebuilt for stars.STARS_BUILD 11 (2026-11-12). 37 = rebuilt for stars.STARS_BUILD 10 (which stars are lifted out changes; 2026-11-12). 36 = rebuilt for the star list of stars.STARS_BUILD 9, which can lift a different set of stars out of the corona (2026-11-12). 35 = a filled prominence core rises over its whole depth, evenly in ratio (FITS test set, softer edge, plateau kept; 2026-10-16). 34 = the filament layer's radial profile smoothed past the rim (4 px), so its own band no longer prints fine rings round the Moon (FITS test set: coherent rings at 1.04-1.6 R gone or cut to a third, 2026-10-16). 33 = the filled prominence core is a membrane (Laplace) fill from the measured pixels around it, lifted to its level inward, and replaces the core's unreliable pixels outright (no seams, arcs or plateau; one test set, 2026-10-16). 32 = a filled prominence core is a soft dome from its measured edge to its level, not a flat plateau with a step at the edge (one test set, 2026-10-16). 31 = prominence core fill finds the core above the limb band and also fills a core the short frames do not cover at all when its rim reads > 1 sigma (one test set came out hollow, 2026-10-16). 30 = MGN normalisation span wide enough for the darkest corona (no flat 0.45 hole where the residual fell below -6 sd; reference set at 8 o'clock, 2026-10-16). 29 = MGN audit 2026-10-12: no along-filament smoothing; MGN scale ladder evenly spaced from the resolution floor (no near-duplicate scale); MGN global term centred on the layer's neutral 0.5; ring-average limb residual removed before MGN (no bright/dark ring 1-12 px out). 28 = the large prominence core in the clean corona filled with a floor, a texture limit and a ceiling (no 1e9 blue pixels, the blue blob beside one test set's big prominence, 2026-10-11); inner and filament detail start at the rim peak. 27 = audit batch 3 (2026-10-10): ring statistics of MGN, FNRGF, the inner corona and the debands follow the limb (the oval, A5); FNRGF fitted from every pixel of each ring (D4); pconv_sigma from the merged noise floor (A7); lifted stars tapered by significance, no zero clip (A8); prominence gate in measured sigma of the smoothed map (A11); inner-detail noise measured against the merge noise (D2); detail sigmas floored at 1.2 px (D3). 26 = filament detail: bands >= 6 px weighted by radial structure past 1.5-2.2 R, target falling as (r/2)^-0.75 (no blotches in the faint corona, 2026-10-10). 25 = filament detail layer (band_detail.npy: per-scale contrast, noise-limited, per-band adaptive gain, 2026-10-10). 24 = stars lifted with the stars.py build-6 list (a catalogue-confirmed faint star is lifted and laid back too, 2026-10-10). 23 = inner detail ring statistics follow the limb (no dark ring 8-20 px outside it, 2026-10-10). 22 = inner detail layer (loops near the limb, inner_detail.npy, 2026-10-10). 21 = sensor artefacts (hot green photosites) no longer lifted as stars (stars.py build 5, 2026-10-10). 20 = catalogue-confirmed stars lifted too (starcat.py, 2026-10-09). 19 = stars lifted out of the corona before every layer (stars.remove, 2026-10-09). 18 = MGN deband fitted from every pixel of each ring (the far-field rings), NAFE not built (2026-10-08); 17: prominence removal no longer puts R/G pixel noise into the corona outside the prominences (promlayer.clean_corona, 2026-10-08); layers rebuilt on the fixed corona. 16: the build-13 recipe restored after the 2026-10-07 audit (recipe 15 rejected 2026-10-08: over-smoothed, long streamers lost); the number only forces the rebuild of recipe-15 caches. 13: along-filament smoothing of the denoised log luminance before every detail layer. 12: saturated prominence cores filled in the prominence layer (promlayer.build_light). 11: NAFE's level-axis tails rolled in, not clipped (no flat black/white plateaus). 10: the large prominence core in the clean corona filled along rows of constant height with the corona's own texture (promlayer._fill_core_polar), no edge for the detail filters. 9: the 0.24 prominence layer: layers built on the merge with its H-alpha light taken out by colour (promlayer.clean_corona), the prominences as their own layer (promlayer.build_light). 8: NAFE statistics exclude the disc and the limb's first 3 px. 7: NAFE flatten follows the limb (the collar round the Moon). 6: MGN prominence holes feathered. 5: prominence gate + mask also from the merge (promlayer.detect). recipe number of the detail layers; the server rebuilds
                            # them from a cached stack when a run's number is older


def _envf(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def radial_scale_blur(L, r, R, s_max, r_a=1.3, r_b=3.0, valid=None):
    """Isotropic Gaussian blur whose sigma grows linearly with radius: 0 up to
    r_a * R, s_max at r_b * R and beyond. Built from four fixed-sigma blurs
    blended by radius (scale-space interpolation), so it costs four filters
    whatever the image size. `valid` (True = keep) makes it a normalized
    convolution, so the disc does not bleed into the corona next to it."""
    s_max = float(s_max)
    if s_max <= 0.0:
        return L
    L = np.asarray(L, np.float32)
    frac = np.clip((r / R - r_a) / max(r_b - r_a, 1e-6), 0.0, 1.0).astype(np.float32)
    sig = frac * s_max
    levels = [0.0, s_max / 3.0, 2.0 * s_max / 3.0, s_max]
    if valid is not None:
        m = valid.astype(np.float32)
        Lm = L * m
    out = np.zeros_like(L)
    wtot = np.zeros_like(L)
    for i, s in enumerate(levels):
        if s <= 0.0:
            b = L
        elif valid is None:
            b = _pgauss(L, s)
        else:
            b = _pgauss(Lm, s) / np.maximum(_pgauss(m, s), 1e-3)
        lo = levels[i - 1] if i > 0 else -1.0
        hi = levels[i + 1] if i + 1 < len(levels) else s_max + 1.0
        w = np.where(sig <= s, np.clip((sig - lo) / max(s - lo, 1e-6), 0, 1),
                     np.clip((hi - sig) / max(hi - s, 1e-6), 0, 1)).astype(np.float32)
        out += w * b
        wtot += w
        del b, w
    out /= np.maximum(wtot, 1e-6)
    if valid is not None:
        out = np.where(valid, out, L)
    return out.astype(np.float32)

# --- progress weighting for the detail stage -------------------------------
# The stage used to split its band of the progress bar evenly by step, and the
# split is nothing like even. Measured wall time (timedetail.py, synthetic
# corona frames, one pass each):
#
#                              10.8 Mpx        43.4 Mpx
#   denoise HDR master            2.9s            18.2s
#   MGN                          26.9s           197.9s
#   FNRGF                         7.6s            22.9s
#   NAFE                         11.1s            56.3s
#   inner corona (all of it)    135.3s          1001.1s
#   prominence colour             0.9s             3.6s
#   tangential filter            11.1s            31.7s
#   ------------------------------------------------------
#   total                       198.7s          1343.9s
#
# Two things follow. The inner-corona block is two thirds to three quarters of
# the stage on its own -- it runs the multiscale normalisation TWICE at full
# resolution, once raw and once denoised (61.0s and 61.7s of its 135.3s at
# 10.8 Mpx) -- so the bar stood still through most of the stage, which is the
# "almost full and needs a long time" of the first field report. And the whole
# stage does not scale with pixel count: 4x the pixels cost 6.8x the time, so
# on a 45 Mpx body it is 22 minutes, not the couple of minutes 6.5% of the bar
# implies. See _BAR_DETAIL in pipeline.py for the band itself.
#
# The weights below are the 43.4 Mpx column (nearest to the cameras in use),
# with the inner block split by its own sub-step measurement. Only ratios
# matter. The MGN-to-inner ratio is 0.199 at 10.8 Mpx and 0.198 at 43.4, so the
# dominant pair is size-stable; the small layers drift a little and are set
# from the large frame. Earthshine is not measured (it was off in both runs)
# and is a placeholder. Every run that finishes now prints its own timing
# summary, which is how these get corrected against real cameras.
_DETAIL_BAND = (0.935, 1.0)
_DETAIL_W = {                 # in pipeline order -- dict order is the order
    # 2026-10-07: re-ordered to the order the steps actually run in (MGN fine
    # follows MGN; it sat near the end, so the bar jumped to 95% within
    # seconds) and partial convolution added -- the largest step of the stage,
    # missing from the table, so the bar sat at 98% for most of the run.
    # Seconds from one test run (24 Mpx, 2026-10-07 report); partial
    # convolution set to about half its pre-FFT cost there.
    "denoise":     2.0,
    "mgn":         4.0,
    "mgn_fine":    3.0,
    "fnrgf":       3.0,
    "nafe":        4.0,
    "pconv":      400.0,       # partial convolution; its radial bands advance the bar
    "inner_bg":    3.0,
    "inner_raw":  35.0,       # first multiscale pass
    "inner_dn":    2.0,       # denoise of the short stack
    "inner_cln":  34.0,       # second multiscale pass
    "prom":        2.0,
    "promdet":     2.0,
    "tangential":     3.0,
    "earth":       2.0,
}


def _detail_fracs():
    lo, hi = _DETAIL_BAND
    tot = float(sum(_DETAIL_W.values()))
    out, c = {}, 0.0
    for k, v in _DETAIL_W.items():
        out[k] = lo + (hi - lo) * c / tot
        c += v
    return out


_DF = _detail_fracs()


def photon_floor(sig_lin, r, r_sky=(0.75, 0.95)):
    """Sigma of log10 luminance from photon noise: C/sqrt(L), calibrated in the
    structure-free far field (fractions of max radius)."""
    sm = np.maximum(_pgauss(sig_lin, 8), 1.0)
    L = np.log10(np.clip(sig_lin, 1.0, None))
    hp = L - _pgauss(L, 2.5)
    rmax = r.max()
    sky = (r > r_sky[0] * rmax) & (r < r_sky[1] * rmax)
    if sky.sum() < 10000:
        sky = r > np.percentile(r, 70)
    mad = 1.4826 * np.median(np.abs(hp[sky] - np.median(hp[sky])))
    C = mad * np.sqrt(np.median(sm[sky]))
    return C / np.sqrt(sm)


def radial_profile_map(L, r, valid, smooth=2.0):
    """Azimuthal mean of L as a function of radius, sampled back onto the image.

    Subtracting this before MGN removes the steep near-limb brightness peak,
    which otherwise survives every local-mean subtraction and shows up as the
    hard bright ring hugging the lunar limb.  Sampled with linear (not nearest)
    interpolation in r, so the steep inner part does not staircase into
    concentric rings."""
    n = int(r.max()) + 2
    ridx = r.astype(np.int32)
    w = valid.astype(np.float32)
    cnt = np.bincount(ridx.ravel(), weights=w.ravel(), minlength=n)[:n]
    ssum = np.bincount(ridx.ravel(), weights=(L * w).ravel().astype(np.float64),
                       minlength=n)[:n]
    prof = ssum / np.maximum(cnt, 1e-6)
    good = cnt > 30
    idx = np.arange(n)
    if good.sum() < 4:
        return np.zeros_like(L)
    prof = np.interp(idx, idx[good], prof[good]).astype(np.float32)
    prof = ndimage.gaussian_filter1d(prof, smooth)
    return ndimage.map_coordinates(prof, [np.clip(r.ravel(), 0, n - 1)],
                                   order=1, mode="nearest").reshape(r.shape)


#: Where the limb-relative ring offset (the Moon's oval, see limb_rel) fades
#: back to a true circle: full offset inside LIMB_REL_FADE[0] R, none beyond
#: LIMB_REL_FADE[1] R. The oval is +-0.7 % of R; outside 2 R a ring 4 px
#: off a circle is neither here nor there, and a true circle keeps the far
#: field identical to before.
LIMB_REL_FADE = (1.6, 2.4)


def limb_rel(r, cy, cx, prof, R, fade=LIMB_REL_FADE):
    """Limb-relative radius: r minus the Moon's per-azimuth excess over R, so
    r_rel == R exactly on the fitted limb (audit 2026-10-10, A5).

    Every ring statistic (fourier_background, fnrgf_robust, _deband) used to
    sample circles about the disc centre while the limb is a 1.5 % oval: at
    R + 3 px, 314 of 360 samples of the first ring sat INSIDE the disc mask,
    and the azimuthal mean of mgn.npy at 1.00-1.02 R swung 0.48-0.65 in step
    with the limb radius (correlation 0.79) -- the collar the render shows
    from 2 px outside the mask. Returns (r_rel, dr) where dr is the 720-sample
    per-azimuth offset to hand to the same functions for their sampling."""
    if prof is None:
        return r, None
    prof = np.asarray(prof, np.float32)
    dr = prof - np.float32(R)
    if float(np.abs(dr).max()) < 0.25:
        return r, None
    dmap = limb_radius_map(dr, r.shape, cy, cx, 0.0)
    fa, fb = fade[0] * R, fade[1] * R
    t = np.clip((fb - r) / max(fb - fa, 1e-6), 0.0, 1.0).astype(np.float32)
    return (r - dmap * t).astype(np.float32), dr


def _limb_dr(dr, ang, rad, R_ref, fade=LIMB_REL_FADE):
    """The per-sample radial offset for a ring at nominal radius `rad`: `dr`
    (720 samples over 0..2 pi) interpolated at `ang`, faded as limb_rel."""
    if dr is None:
        return 0.0
    n = len(dr)
    a = (np.asarray(ang) % (2 * np.pi)) / (2 * np.pi) * n
    ext = np.concatenate([dr, dr[:1]])
    d = np.interp(a, np.arange(n + 1), ext)
    fa, fb = fade[0] * R_ref, fade[1] * R_ref
    t = float(np.clip((fb - rad) / max(fb - fa, 1e-6), 0.0, 1.0))
    return d * t


def fourier_background(L, r, cy, cx, r0, order=2, na=360, smooth=6.0, dense=False,
                       dr=None, R_ref=None):
    """Low-order-in-azimuth radial background mu(r,theta) of log luminance.

    MGN needs its input flattened first, or the corona's own envelope dominates
    the local statistics. An azimuthal MEAN profile is not enough: the corona
    can be several times brighter on one side, so a mean leaves a large residual
    gradient at every azimuth, which inflates the local sigma and crushes the
    fine structure MGN exists to show. Order 2 in azimuth tracks that envelope
    while being far too smooth to absorb streamers or plumes."""
    H, W = L.shape
    rmax = int(np.hypot(max(cy, H - cy), max(cx, W - cx))) + 8
    nr = max(rmax - r0, 2)
    ang = np.linspace(0, 2 * np.pi, na, endpoint=False)
    cols = [np.ones(na)]
    for m in range(1, order + 1):
        cols += [np.cos(m * ang), np.sin(m * ang)]
    Adm = np.stack(cols, 1)
    sa, ca = np.sin(ang), np.cos(ang)
    nc = 2 * order + 1
    mu = np.zeros((nr, na), np.float32)
    cov_r = np.zeros(nr, np.float32)
    for i in range(nr):
        rad = r0 + i
        # DENSE (MGN ring fix, 2026-10-08): fit each ring from every pixel on
        # it (one sample per px of arc) instead of 360 samples. With 360 the
        # fit of an order-6 trend to a noise-normalised layer carried
        # sigma*sqrt(13/360) of noise per ring, independent from ring to ring
        # and only 2 px smoothed: subtracted from the layer it printed
        # concentric arcs, 3-6x the noise's own power at 15-60 px periods in
        # the far field. The trend is still evaluated on the 360 grid.
        if dense:
            nai = max(na, int(2 * np.pi * rad))
            angi = np.linspace(0, 2 * np.pi, nai, endpoint=False)
            sai, cai = np.sin(angi), np.cos(angi)
            colsi = [np.ones(nai)]
            for m in range(1, order + 1):
                colsi += [np.cos(m * angi), np.sin(m * angi)]
            Ai = np.stack(colsi, 1)
        else:
            nai, sai, cai, Ai, angi = na, sa, ca, Adm, ang
        # limb-relative (audit A5): the ring follows the Moon's oval near the
        # limb; `r` from the caller is then limb_rel's r_rel, so the lookup
        # below lands on the same ring
        _dd = _limb_dr(dr, angi, rad, R_ref if R_ref else r0)
        ys = cy + (rad + _dd) * sai
        xs = cx + (rad + _dd) * cai
        ok = (ys >= 0) & (ys <= H - 1) & (xs >= 0) & (xs <= W - 1)
        nok = int(ok.sum())
        if nok < 24:
            mu[i] = mu[i - 1]
            cov_r[i] = cov_r[i - 1]
            continue
        # damp the harmonics CONTINUOUSLY as coverage falls, instead of dropping
        # the order in integer steps: a step changes mu discontinuously from one
        # ring to the next and paints a hard concentric circle into the output
        cov = nok / float(nai)
        cov_r[i] = cov
        lam = 1e-4 / max(cov, 1e-3) ** 4
        rg = np.diag([0.0] + [lam * ((m + 1) // 2) ** 2 for m in range(1, nc)])
        A = Ai[ok]
        v = ndimage.map_coordinates(L, [ys[ok], xs[ok]], order=1)
        w = np.ones(nok)
        for _ in range(3):
            Aw = A * w[:, None]
            coef = np.linalg.solve(Aw.T @ A + rg * nok, Aw.T @ v)
            res = v - A @ coef
            sg = max(1.4826 * np.median(np.abs(res)), 1e-6)
            w = 1.0 / np.maximum(np.abs(res) / (2.0 * sg), 1.0)
        mu[i] = Adm @ coef
    blend = (1.0 - np.clip((cov_r - 0.3) / 0.4, 0, 1))[:, None].astype(np.float32)
    mu = ((1 - blend) * _pgauss(mu, (smooth, 0))
          + blend * _pgauss(mu, (8 * smooth, 0)))
    th = np.arctan2(np.arange(H, dtype=np.float32)[:, None] - cy,
                    np.arange(W, dtype=np.float32)[None, :] - cx)
    tidx = (th % (2 * np.pi)) / (2 * np.pi) * na
    ridx = np.clip(r - r0, 0, nr - 1)
    return ndimage.map_coordinates(np.concatenate([mu, mu[:, :1]], 1),
                                   [ridx.ravel(), tidx.ravel()], order=1,
                                   mode="nearest").reshape(H, W)


STRUCT_BANDS = ((2, 4), (4, 8), (8, 16), (16, 32), (32, 64))   # px, period
STRUCT_RINGS = (1.15, 1.4, 1.7, 2.0, 2.4, 2.8, 3.2, 3.6, 4.0)   # in R
STRUCT_MIN = 1.5        # radial/tangential power ratio that counts as structure


def structure_extent(L, r, R, cy, cx, valid, n=256, angles=18):
    """WHERE THIS STACK CARRIES CORONAL STRUCTURE, PER SCALE (0.23.9).

    For each band of STRUCT_BANDS and each ring of STRUCT_RINGS, patches of n
    px around the ring are Fourier-transformed and the power with wave-vector
    across the radial direction (radial streaks -- coronal structure) is
    divided by the power along it (tangential arcs). Isotropic noise gives 1
    whatever its correlation; demosaic and denoise texture too, which is what
    fools a band-pass-slope test such as resolution_floor. The corona is
    radial and gives well over 1. The extent of a band is the outermost ring
    where the median ratio over the angles is still >= STRUCT_MIN.

    Returns (extents, table): extents[i] is the extent of band i in R, 0.0
    when no ring qualifies, or None when the band is still structured at the
    outermost ring that fits in the frame (no end found -- never fade); table
    is the ratio per band and ring for the log and the report.

    This is the one measurement here that is ABOUT THE DATA rather than about
    a formula: a bigger aperture, more frames or better seeing move the
    extents outward and the fine bands come alive; a small lens moves them
    in. Plate scale enters through R, exposure through the noise -- nothing
    is read from EXIF, because seeing, focus, tracking and the merge are what
    set the outcome and none of them is in a header."""
    H, W = L.shape
    fy = np.fft.fftfreq(n)[:, None]
    fx = np.fft.fftfreq(n)[None, :]
    fr = np.hypot(fx, fy)
    fang = np.arctan2(fy, fx)
    with np.errstate(divide="ignore"):
        per = 1.0 / fr
    han = np.hanning(n)[:, None] * np.hanning(n)[None, :]
    table = {}
    for rr in STRUCT_RINGS:
        rows = []
        for ai in range(angles):
            ang = 2.0 * np.pi * ai / angles
            px, py = cx + rr * R * np.cos(ang), cy + rr * R * np.sin(ang)
            y0, x0 = int(py - n / 2), int(px - n / 2)
            if y0 < 0 or x0 < 0 or y0 + n > H or x0 + n > W:
                continue
            if valid is not None and not valid[y0:y0 + n, x0:x0 + n].all():
                continue
            C = L[y0:y0 + n, x0:x0 + n].astype(np.float64)
            C = (C - _pgauss(C, 40.0)) * han
            P = np.abs(np.fft.fft2(C)) ** 2
            d = np.abs(((fang - ang) + np.pi / 2) % np.pi - np.pi / 2)
            row = []
            for a, b in STRUCT_BANDS:
                band = (per >= a) & (per < b)
                along = P[band & (d < np.radians(25))].sum()
                across = P[band & (d > np.radians(65))].sum()
                row.append(across / max(along, 1e-30))
            rows.append(row)
        if len(rows) >= max(4, angles // 3):
            table[rr] = [float(v) for v in np.median(np.array(rows), axis=0)]
    extents = []
    for bi in range(len(STRUCT_BANDS)):
        rings = sorted(table)
        if not rings:
            extents.append(None)
            continue
        last = 0.0
        for rr in rings:
            if table[rr][bi] >= STRUCT_MIN:
                last = rr
        if last >= rings[-1] - 1e-9:
            extents.append(None)          # structured out to the edge: never fade
        else:
            extents.append(float(last))
    return extents, table


def structure_band(scale_px):
    """Which STRUCT_BANDS entry an MGN scale (Gaussian sigma) lives in: the
    residual from a blur of sigma s carries features of about 2 s across."""
    p = 2.0 * float(scale_px)
    for i, (a, b) in enumerate(STRUCT_BANDS):
        if p < b:
            return i
    return None


def mgn_fade_map(scale_px, r, R, extents=None):
    """0.23.9: per-scale radial weight for MGN. None = the scale is always on.

    With `extents` (from structure_extent) the fade is MEASURED on this stack:
    a scale stays at full weight to 0.3 R beyond the outermost ring where its
    band still shows coronal structure, then fades to zero over 0.9 R. A band
    with structure to the edge of the frame never fades; a band with none
    anywhere fades from 1.3 to 2.2 R -- never inside 1.3 R, because the test
    is blind to the loops and plumes at the limb (tangential tops, prominence
    residue) and the inner corona is not the place to guess.

    Without `extents`, the thresholds are the reference set's (R = 618 px)."""
    if extents is not None:
        bi = structure_band(scale_px)
        if bi is None or bi >= len(extents):
            return None
        ext = extents[bi]
        if ext is None:
            return None
        ra = max(ext + 0.3, 1.3)
        rb = ra + 0.9
        return np.clip((rb - r / R) / (rb - ra), 0.0, 1.0).astype(np.float32)
    u = scale_px * 618.0 / max(float(R), 1.0)
    if u >= 16.0:
        return None
    if u >= 8.0:
        ra, rb = 2.0, 4.0
    elif u >= 4.0:
        ra, rb = 1.6, 3.0
    else:
        ra, rb = 1.3, 2.5
    return np.clip((rb - r / R) / (rb - ra), 0.0, 1.0).astype(np.float32)


def mgn(L, floor_map=None, scales=(1.25, 2.5, 5, 10, 20, 40),
        gains=(0.907, 0.976, 0.994, 0.998, 0.999, 1.0), k=0.7, noise_k=2.0,
        global_wt=0.12, global_gamma=3.2, norm_span=None, valid=None,
        bandlimit=0.0, bandlimit_min=0.0, fade=None):
    """Multiscale Gaussian Normalization (Morgan & Druckmuller 2014).

    0.23.9 additions, both off by default so the inner-corona passes are what
    they were (see the NOISE block above for the measurements):
    `bandlimit`     for scales >= `bandlimit_min` px, the residual I - B_w is
                    taken from the image pre-blurred at bandlimit * w, so a
                    coarse term no longer carries every pixel of noise.
    `fade`          one weight map (or None = always on) per scale, from
                    mgn_fade_map; each scale's term is multiplied by it, so a
                    faded scale contributes nothing and the layer tapers
                    towards flat 0.5 where every scale has faded.

    Scales and per-scale gains follow the paper: w = 1.25, 2.5, 5, 10, 20, 40,
    and g_i from its Fig. 4 (the mean local standard deviation of pure noise at
    each kernel width, which is what the gains correct for) -- 0.907 at w=1.25
    rising to ~1 by w=5. The earlier hand-set gains over-suppressed the two
    finest scales.

    `valid`: optional mask.  Where given, the per-scale local mean and local
    standard deviation are computed by normalized convolution, so the occulted
    lunar disc contributes nothing to the statistics of the corona just outside
    it (a flat plateau bleeding into the wide kernels used to produce a bright
    halo band around the limb).

    WHERE THIS DEPARTS FROM THE PAPER, stated because the report cites it.
    Eq. 5 there is

        I = h C'_g + (1 - h) (1/n) SUM g_i C'_i

    where C'_g is a globally gamma-normalised version of the whole image, added
    "to give contextual information of the largest scale structure", and the
    paper uses h = 0.7. So in Morgan & Druckmuller most of the output is that
    global term.

    Here `global_wt` is 0.12 by default and the inner-corona passes call with
    0.0. That is deliberate and it follows from a difference in what the layer
    is FOR. Their MGN is the finished picture of an AIA disc, so it has to
    carry its own large-scale context or the disc stops looking like a disc.
    Ours is a DETAIL layer: the renderer builds the brightness envelope
    separately and adds this on top of it, and the radial profile has already
    been removed before normalisation. A large global term would put the
    envelope back and the two would double up.

    `k` is 0.8 at the corona call sites against the paper's 0.7, which is a
    taste setting on the arctan and nothing more.

    Everything else follows the paper: the scale ladder w = 1.25, 2.5, 5, 10,
    20, 40, the per-scale gains from its Fig. 4, and gamma = 3.2."""
    if valid is None:
        lo, hi = (np.percentile(L, 0.5), np.percentile(L, 99.95)) if norm_span is None else norm_span
        m = None
    else:
        lo, hi = (np.percentile(L[valid], 0.5), np.percentile(L[valid], 99.95)) \
            if norm_span is None else norm_span
        m = valid.astype(np.float32)
    xn = np.clip((L - lo) / (hi - lo), 0, 1)
    if m is not None:
        xn *= m
    fl = None if floor_map is None else floor_map / (hi - lo)
    acc = np.zeros_like(xn)
    _fade = list(fade) if fade is not None else [None] * len(list(scales))
    _any_fade = any(f is not None for f in _fade)
    wsum = np.zeros_like(xn) if _any_fade else None
    for wsc, g, fm in zip(scales, gains, _fade):
        # the image this scale's residual is taken from: the input itself, or
        # (band-limited) the input pre-blurred at a fraction of the scale
        if bandlimit > 0.0 and wsc >= bandlimit_min:
            sb = float(wsc) * float(bandlimit)
            if m is None:
                xs = _pgauss(xn, sb)
            else:
                xs = _pgauss(xn, sb) / np.maximum(
                    _pgauss(m, sb), 1e-3) * m
        else:
            xs = xn
        if m is None:
            B = _pgauss(xn, wsc)
            S = np.sqrt(np.maximum(_pgauss((xs - B) ** 2, wsc), 1e-12))
        else:
            Vb = np.maximum(_pgauss(m, wsc), 1e-3)
            B = _pgauss(xn, wsc) / Vb
            d = (xs - B) * m
            S = np.sqrt(np.maximum(_pgauss(d * d, wsc) / Vb, 1e-12))
            del d, Vb
        S = np.maximum(S, 0.004)
        if fl is not None:
            S = np.maximum(S, noise_k * fl)
        term = g * np.arctan(k * (xs - B) / S)
        if _any_fade:
            if fm is None:
                acc += term
                wsum += 1.0
            else:
                acc += fm * term
                wsum += fm
        else:
            acc += term
        del B, S, term
        if xs is not xn:
            del xs
    # DIVIDE BY THE NUMBER OF SCALES USED, NOT THE SUM OF ALL SUPPLIED GAINS.
    #
    # The paper's Eq. 5 is  I = h*C'_g + ((1-h)/n) * sum_i g_i C'_i,  with n the
    # number of scales. This divided by sum(gains) instead. With the paper's six
    # scales and six gains that is a harmless 2% (5.874 vs 6) -- but `scales` is
    # built per image by scale_ladder(), which COLLAPSES scales the resolution
    # floor has merged and routinely returns fewer than six, while `gains` stays
    # six long. zip() then uses the first n gains and this line still divided by
    # all six, so the whole layer came out under-scaled:
    #
    #   scales used   5      4      3
    #   amplitude   x0.83  x0.66  x0.49
    #
    # A short consumer zoom or any camera whose floor merges the fine end -- exactly the
    # case resolution_floor() was written for -- lost up to half the layer, and
    # `mgnContrast` silently absorbed it.
    _g = list(gains)[:len(list(scales))]
    # ALWAYS the paper's 1/n with n = the number of scales supplied (recipe 3).
    # Recipe 1-2 divided by the per-pixel count of scales still active, and
    # that undid the fade: where only fading scales were left -- the fine-only
    # layer behind the detail-balance slider -- the last one stayed at FULL
    # amplitude right up to the radius where its weight hit zero, then the
    # layer dropped to flat 0.5 in one step: a noisy disc with a hard edge at
    # 3 R with Detail balance at 1. Dividing by n lets a faded term go to
    # zero like any other term going quiet, so the layer tapers.
    acc /= max(len(_g), 1)
    if _any_fade:
        del wsum
    out = (0.5 + acc / np.pi)
    if global_wt > 0:
        # CENTRED (build 29). Here xn is the flattened residual mapped to 0..1,
        # so it sits around 0.5 and xn**(1/3.2) around 0.80: uncentred, the
        # term lifted the whole layer by global_wt * 0.30 (+0.036 at 0.12,
        # layer mean 0.536), while the disc, masked holes and the feathers are
        # set to 0.5 -- so "no detail" printed darker than the corona beside
        # it. Shifting the term by its value at the neutral keeps its detail
        # (it carries the un-normalised residual and lifts S/N slightly,
        # measured 0.50 -> 0.53) and puts the layer's neutral back at 0.5.
        _g0 = 0.5 ** (1 / global_gamma)
        out = global_wt * (xn ** (1 / global_gamma) - _g0 + 0.5) + (1 - global_wt) * out
    if m is not None:
        out = out * m + 0.5 * (1 - m)
    return out


# ---------------------------------------------------------------------------
# THE PARTIAL-CONVOLUTION ENHANCEMENT CHAIN.
#
#     im_enhanced = im_log + a*M_1 + b*M_2 + c*M_4 + ...
#     M_s (unsharp mask of size s) = im_log - im_blur(s)
#
# straight off the published slide, with im_blur the POLAR-ORIENTED, PARTIAL blur of the
# log-mapped image and the amplification factors the example's 100 / 60 / 20 /
# 10 at 2 / 4 / 8 / 16 px.
#
# WHY THIS IS NOT WHAT THE OTHER LAYERS DO, which is the whole point. MGN
# and NAFE all NORMALISE: they divide the local residual by the local standard
# deviation, or replace it by its rank. That is what makes them able to show the
# inner and outer corona at once, and it is also what makes every part of the
# frame end up with the SAME texture amplitude -- faint structure and noise come
# out equally strong, which reads as coarse. The partial convolution's combination is LINEAR: a
# fixed scalar per scale, nothing divided by anything local. Faint stays faint.
# That difference, not the filter kernels, is why the published slides look finer than
# our composite did.
#
# WHY THE POLAR BLUR MATTERS, and why the note below was the wrong test for it.
# In the polar image the blur is a plain Gaussian of sigma s in BOTH axes, so
# back in the picture the radial width is s px everywhere while the tangential
# width is s * r / r_max -- narrow near the limb, growing outwards. The kernel
# therefore averages ALONG a streamer and not across it, by a margin that
# increases with radius. The published recipe: "you'll have poor noise performance in the outer
# corona in particular"; what sets this apart from a plain high-pass filter is
# the polar transformation.
#
# The ACHF note below measured a DIFFERENT kernel -- Druckmullerova's, whose
# arc-length term makes the tangential width a constant physical distance, which
# is what makes it nearly isotropic at our scales. That measurement is correct
# and it does not apply here: the partial-convolution kernel is anisotropic BY CONSTRUCTION and
# by a factor of r_max/r, which on this geometry is about 8x at the limb.
# ---------------------------------------------------------------------------

PCONV_SCALES = (2.0, 4.0, 8.0, 16.0, 32.0)
PCONV_LIMB_PAD = 5.0     # px beyond the render's disc mask that the masks treat as Moon
# The published example is 100 / 60 / 20 / 10 at 2 / 4 / 8 / 16 px. Scaled to 1.0
# at the finest and extended by one octave for frames larger than its.
PCONV_GAINS = (1.0, 0.6, 0.2, 0.1, 0.05)


def _wrap_gauss(a, st, rows=256):
    """gaussian_filter1d(a, st, axis=1, mode="wrap"), by FFT for long kernels:
    the same truncated kernel (radius int(4 st + 0.5)), folded onto the circle.
    Row blocks of `rows`, so the float64 transform never holds the whole
    polar band at once (audit 2026-10-10: memory)."""
    rad = int(4.0 * float(st) + 0.5)
    n = a.shape[1]
    if 2 * rad + 1 <= 48:
        return ndimage.gaussian_filter1d(a, st, axis=1, mode="wrap")
    x = np.arange(-rad, rad + 1, dtype=np.float64)
    k = np.exp(-0.5 * (x / float(st)) ** 2); k /= k.sum()
    kc = np.zeros(n, np.float64)
    np.add.at(kc, x.astype(np.int64) % n, k)
    from scipy import fft as _sfft
    K = _sfft.rfft(kc)[None, :]
    out = np.empty(a.shape, np.float32)
    for r0 in range(0, a.shape[0], rows):
        r1 = min(a.shape[0], r0 + rows)
        out[r0:r1] = _sfft.irfft(_sfft.rfft(a[r0:r1].astype(np.float64), axis=1, workers=-1) * K,
                                 n=n, axis=1, workers=-1).astype(np.float32)
    return out


def _corr_rows(a, ker, cache=None):
    """correlate1d(a, ker, axis=0, mode="nearest"), by FFT for long kernels.
    `cache` (a dict per input array) keeps the input's transform, so the
    moment kernels of one scale share one forward FFT."""
    L = (len(ker) - 1) // 2
    if len(ker) <= 33:
        return ndimage.correlate1d(a, ker, axis=0, mode="nearest")
    from scipy import fft as _sfft
    m = a.shape[0] + 2 * L
    nf = _sfft.next_fast_len(m + 2 * L + 1, real=True)
    key = (L, nf)
    if cache is not None and cache.get("key") == key:
        A = cache["A"]
    else:
        ap = np.pad(a.astype(np.float64), ((L, L), (0, 0)), mode="edge")
        A = _sfft.rfft(ap, n=nf, axis=0, workers=-1)
        del ap
        if cache is not None:
            cache["key"], cache["A"] = key, A
    kc = np.zeros(nf, np.float64)
    kc[:2 * L + 1] = np.asarray(ker, np.float64)[::-1]      # correlation = convolution with the flipped kernel
    out = _sfft.irfft(A * _sfft.rfft(kc)[:, None], n=nf, axis=0, workers=-1)
    return out[2 * L:2 * L + a.shape[0]].astype(np.float32)


def _corr_rows_multi(a, kers, cols=4096):
    """_corr_rows for several kernels of one length at once, in column
    blocks: one forward transform per block serves every kernel, and the
    float64 transform of a 31 000-column polar band (255 MB, twice, plus its
    products) never exists whole (audit 2026-10-10: the partial convolution
    peaked at 5.4 GB on a 44 Mpx merge). Same arithmetic as _corr_rows
    kernel by kernel."""
    L = (len(kers[0]) - 1) // 2
    if len(kers[0]) <= 33:
        return [ndimage.correlate1d(a, k, axis=0, mode="nearest") for k in kers]
    from scipy import fft as _sfft
    m = a.shape[0] + 2 * L
    nf = _sfft.next_fast_len(m + 2 * L + 1, real=True)
    Ks = []
    for ker in kers:
        kc = np.zeros(nf, np.float64)
        kc[:2 * L + 1] = np.asarray(ker, np.float64)[::-1]
        Ks.append(_sfft.rfft(kc)[:, None])
    outs = [np.empty(a.shape, np.float32) for _ in kers]
    for c0 in range(0, a.shape[1], cols):
        c1 = min(a.shape[1], c0 + cols)
        ap = np.pad(a[:, c0:c1].astype(np.float64), ((L, L), (0, 0)), mode="edge")
        A = _sfft.rfft(ap, n=nf, axis=0, workers=-1)
        del ap
        for o, K in zip(outs, Ks):
            o[:, c0:c1] = _sfft.irfft(A * K, n=nf, axis=0,
                                      workers=-1)[2 * L:2 * L + a.shape[0]].astype(np.float32)
        del A
    return outs


def _solve_first(N, D):
    """First component of the solution of N u = D for stacks of 2x2 or 3x3
    systems, by Cramer's rule (np.linalg.solve's answer, without its overhead).
    None when every system is singular."""
    nn = N.shape[-1]
    if nn == 2:
        det = N[..., 0, 0] * N[..., 1, 1] - N[..., 0, 1] * N[..., 1, 0]
        num = D[..., 0] * N[..., 1, 1] - N[..., 0, 1] * D[..., 1]
    elif nn == 3:
        a, b, c = N[..., 0, 0], N[..., 0, 1], N[..., 0, 2]
        d, e, f = N[..., 1, 0], N[..., 1, 1], N[..., 1, 2]
        g, h, i = N[..., 2, 0], N[..., 2, 1], N[..., 2, 2]
        det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
        p, q, r = D[..., 0], D[..., 1], D[..., 2]
        num = p * (e * i - f * h) - b * (q * i - f * r) + c * (q * h - e * r)
    else:
        try:
            return np.linalg.solve(N, D[..., None])[..., 0, 0]
        except np.linalg.LinAlgError:
            return None
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(det != 0, num / det, np.nan)


def polar_partial_blur(f, w, cy, cx, sigmas, band=384, progress=None,
                       w_ref=None, order=1, frac_span=None):
    """The partial convolution's im_blur: blur f in heliocentric polar coordinates, with the
    convolution PARTIAL so the masked pixels (w = 0) contribute nothing.

    f      log-mapped image
    w      weight image -- 0 on the Moon, prominences and anything else excluded
    sigmas one blur per scale, in pixels of RADIUS and of ARC
    w_ref  optional second weight; the returned coverage is then the coverage
           under `w` divided by the coverage under `w_ref`, so a caller can ask
           "how much did the PROMINENCE mask alone take away" (see build_pconv)
    order  0: weighted mean (Druckmullerova thesis eq. 5.2). 1: weighted
           linear fit along the radius, evaluated at the pixel (Knutsson &
           Westin 1993 sec. 3.5) -- see THE LIMB below.

    Returns one blurred image per sigma, in the same order, plus coverages.

    Only the blurred component makes the polar round trip. The unsharp mask is
    taken in Cartesian space as f - blur, so the interpolation of the warp can
    soften the blur -- which is already smooth -- but can never touch the detail
    the mask is there to carry.

    THE TANGENTIAL SIGMA IS IN ARC LENGTH (0.23.6). The polar grid is sampled
    at one pixel of arc at r_max, and this used to blur with the SAME sigma in
    both grid axes -- so at radius r the tangential sigma was sigma * r/r_max:
    on the reference set, 0.25 px for the 2 px mask at the limb and 4 px
    for the 32 px one. Every mask was a radial-only high-pass near the Sun and
    passed tangential grain at every scale; measured, the sub-3 px tangential
    content at 1.1-1.5 R was 2-3x the photon sigma in all five masks, which is
    demosaic/denoise texture the noise threshold cannot reach. Druckmullerova's
    kernel (thesis eq. 5.1) is a Gaussian in radius times a Gaussian in ARC
    LENGTH r*(phi - phi0), "so that the size of the structures that are
    enhanced with one value of sigma is constant through the whole image". So
    here the tangential sigma in grid samples is sigma * nth / (2 pi r), per
    radial band, and the bands grow geometrically outward so that r varies by
    at most 25% inside one.

    THE LIMB (0.23.6). A weighted mean whose kernel is one-sided -- every valid
    sample outside the Moon, none inside -- is biased on a slope: the mean sits
    below the centre pixel on a falling corona, the residual is positive, and
    that printed as rings in the first 60 px outside the disc mask at every
    scale, as big as the whole structure signal. Normalized convolution with a
    basis of {1, rho} instead of {1} is a local weighted least-squares LINE fit
    along the radius, evaluated at the pixel, and is unbiased on a linear
    gradient however one-sided the kernel (Knutsson & Westin 1993, eq. 9). Far
    from any mask the two are identical: under a symmetric kernel the linear
    term is orthogonal to the constant, so the fitted value at the centre IS the
    weighted mean. It costs three more Gaussian blurs per scale and a 2x2 solve
    per pixel, all inside the band loop. Where the fit is ill-conditioned --
    coverage near zero, or every sample at one radius -- it falls back to the
    mean.
    """
    H, W = f.shape
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    rc = np.sqrt(yy * yy + xx * xx)
    tc = np.arctan2(yy, xx)
    rmax = float(rc.max()) + 1.0
    nr = int(np.ceil(rmax))
    nth = int(np.ceil(2.0 * np.pi * rmax))
    tc = np.mod(tc, 2.0 * np.pi).astype(np.float32)      # azimuth, for the per-band grid
    fw = (f * w).astype(np.float32)
    outs = [np.empty((H, W), np.float32) for _ in sigmas]
    covs = [np.zeros((H, W), np.float32) for _ in sigmas]
    pad = int(np.ceil(4.0 * max(sigmas))) + 2
    # geometric bands: r changes by <= 25% inside one, so one tangential sigma
    # per band is within 12% of the arc-length value everywhere in it
    # BAND HEIGHT CAPPED AT 256 ROWS (audit 2026-10-10): the outer bands were
    # up to 512 rows + 2 x 130 rows of padding, 96 MB per polar array and
    # ~14 of them alive per scale -- 5.4 GB peak on a 44 Mpx merge, which is
    # what an 8 GB machine cannot do. Halving the outer bands halves that,
    # and the tangential sigma, evaluated at each band's mid radius, is then
    # within +-6 % of the arc-length value across the band instead of +-12 %.
    # Inner bands (r < 1024 px) are unchanged: the 1.25 ratio limits them.
    edges = [0]
    while edges[-1] < nr:
        edges.append(min(nr, max(edges[-1] + 96, int(edges[-1] * 1.25)),
                         edges[-1] + 256))
    nb = len(edges) - 1
    # the bar's share of each band: its width, 0 for a band with nothing to
    # blur (inside the Moon), so the bar does not leap there
    _bw = []
    for bi in range(nb):
        _s = (rc >= edges[bi]) & (rc < edges[bi + 1])
        _bw.append(float(edges[bi + 1] - edges[bi]) if (_s.any() and (w[_s] > 0).any()) else 0.0)
    _bc = np.cumsum(_bw) / max(sum(_bw), 1e-9)
    for bi in range(nb):
        r0, r1 = edges[bi], edges[bi + 1]
        a0, a1 = max(0, r0 - pad), min(nr, r1 + pad)
        # THE POLAR GRID PER BAND (audit 2026-10-10, C2): one sample per px
        # of arc at the band's OUTER radius, not at the frame corner's for
        # every band. The grid used to be 31 000 columns at every radius --
        # 8x oversampled at the limb, where the widest tangential kernels
        # are. Half the work of the whole blur, and the inner bands' memory.
        nth_b = int(min(nth, max(4096, np.ceil(2.0 * np.pi * (a1 + 1)))))
        dth = 2.0 * np.pi / nth_b
        th = (np.arange(nth_b, dtype=np.float32) * dth)
        cth, sth = np.cos(th), np.sin(th)
        del th
        ra = np.arange(a0, a1, dtype=np.float32)
        sy = (cy + ra[:, None] * sth[None, :])
        sx = (cx + ra[:, None] * cth[None, :])
        crd = np.stack([sy, sx])
        del sy, sx, cth, sth
        FW = ndimage.map_coordinates(fw, crd, order=1, mode="nearest")
        WW = ndimage.map_coordinates(w, crd, order=1, mode="nearest")
        WR = (ndimage.map_coordinates(w_ref, crd, order=1, mode="nearest")
              if w_ref is not None else None)
        del crd
        sel = (rc >= r0) & (rc < r1)
        if not sel.any() or not (w[sel] > 0).any():
            # nothing to blur here (a band entirely inside the Moon): the
            # masks are zeroed there anyway, and the widest tangential
            # kernels live at the smallest radii
            for k in range(len(sigmas)):
                outs[k][sel] = 0.0
            del FW, WW, WR
            continue
        rr = (rc[sel] - a0).astype(np.float32)
        tt = (tc[sel] / np.float32(dth)).astype(np.float32)
        dst = np.stack([rr, tt])
        # the radial coordinate of every polar sample, centred on the band so
        # rho^2 stays small in float32
        rmid = 0.5 * (r0 + r1)
        for k, sg in enumerate(sigmas):
            st = max(float(sg) * nth_b / (2.0 * np.pi * max(rmid, 1.0)), 0.3)
            G = lambda a: _wrap_gauss(ndimage.gaussian_filter1d(a, sg, axis=0, mode="nearest"), st)
            # MOMENTS ABOUT THE PIXEL, NOT ABOUT THE BAND CENTRE (build 9).
            # The basis {1, rho, rho^2} used to be measured from the band's
            # middle radius, so a 2 px kernel 300 px from it was fitting a
            # parabola through three nearly parallel columns: condition
            # number ~ (rho/sigma)^4, moments in float32, and at the radii
            # where the cancellation went worst the solve returned noise --
            # full rings of it, 10x the mask rms, at r = 1175, 1459, ... on
            # the reference set. Reproduced on white noise; the row list
            # matched. With the kernel-weighted basis g(x) x^k / sigma^k the
            # normal matrix is O(1) everywhere and the fitted value at the
            # pixel is just the constant term.
            L = int(np.ceil(4.0 * sg)) + 1
            xk = np.arange(-L, L + 1, dtype=np.float64)
            gk = np.exp(-0.5 * (xk / sg) ** 2)
            gk /= gk.sum()

            # SPEED (2026-10-07): the tangential blur is the same for every
            # moment, and separable filters on different axes commute, so it is
            # taken once per input (2x per scale instead of 8x), by FFT when its
            # kernel is long. The radial moment kernels go by FFT from 16 px up.
            TWW = _wrap_gauss(WW, st)
            TFW = _wrap_gauss(FW, st)

            def _ker(kk):
                return (gk * (xk / sg) ** kk).astype(np.float32)
            no = min(int(order), 2) if order >= 1 else 0
            # every moment of one scale from one forward transform per
            # column block (_corr_rows_multi); n0 and d0 are the zeroth
            ms = _corr_rows_multi(TWW, [_ker(kk) for kk in range(0, 2 * no + 1)])
            del TWW
            ds = _corr_rows_multi(TFW, [_ker(kk) for kk in range(0, no + 1)])
            del TFW
            n0, d0 = ms[0], ds[0]
            B = d0 / np.maximum(n0, 1e-4)
            if order >= 1:
                nn = no + 1
                for c0 in range(0, n0.shape[0], 64):
                    c1 = min(n0.shape[0], c0 + 64)
                    N = np.empty(n0[c0:c1].shape + (nn, nn), np.float64)
                    for i_ in range(nn):
                        for j_ in range(nn):
                            N[..., i_, j_] = ms[i_ + j_][c0:c1]
                        N[..., i_, i_] += 1e-9
                    D = np.stack([d_[c0:c1] for d_ in ds], -1).astype(np.float64)
                    u = _solve_first(N, D)
                    if u is None:
                        continue
                    fin = (n0[c0:c1] > 1e-3) & np.isfinite(u)
                    B[c0:c1] = np.where(fin, u, B[c0:c1]).astype(np.float32)
                del ms, ds
            outs[k][sel] = ndimage.map_coordinates(B, dst, order=1, mode="nearest")
            cv = n0 if WR is None else n0 / np.maximum(G(WR), 1e-4)
            covs[k][sel] = ndimage.map_coordinates(cv, dst, order=1, mode="nearest")
            del B, n0, d0, cv
        del FW, WW, WR, dst, rr, tt, sel
        if progress is not None:
            progress.log(f"  partial convolution: radial band {bi + 1}/{nb}",
                         None if frac_span is None else
                         frac_span[0] + (frac_span[1] - frac_span[0]) * float(_bc[bi]))
    return outs, covs



# ---------------------------------------------------------------------------
# ACHF: TESTED AND REJECTED as a DROP-IN FOR OUR SCALES. This is Druckmullerova's
# kernel, not the partial convolution's -- see the block above before reading it as a rejection of
# polar filtering in general.
#
# Druckmullerova's thesis calls ACHF "the best nowadays used structure
# enhancement technique for images of the solar corona from total solar eclipses
# in white light" (p.68), and it is the one method in that literature we do not
# have. Its kernel (thesis eq. 5.1, p.67) is
#
#     C_{r,phi}(rho, varphi) = exp( -[ (r-rho)^2 + (r(varphi-phi))^2 ] / 2 sigma^2 )
#
# -- a Gaussian in radius crossed with a Gaussian in ARC LENGTH along a
# Sun-centred circle -- applied as f minus its normalized convolution (eq. 5.2),
# with the Moon excluded by the weight function.
#
# Implemented exactly, including the arc-length term (which is what this
# session's earlier polar-convolution attempt got wrong: it used a constant
# kernel in polar-GRID units, i.e. an arc length growing linearly with radius),
# and with only the blurred component making the polar round trip so that
# interpolation cannot contaminate the residual. Then compared against an
# isotropic kernel through an IDENTICAL normalise-and-arctan path with an
# IDENTICAL scale ladder, so the only difference was the kernel shape:
#
#     shell          isotropic        ACHF           change
#     1.02-1.15 R    0.0701           0.0770          +10%
#     1.15-1.40 R    0.0610           0.0607           -1%
#     1.40-1.80 R    0.0438           0.0450           +3%
#     1.80-2.60 R    0.0465           0.0491           +6%
#     2.60-3.40 R    0.0530           0.0554           +4%
#
# and side by side the two images are indistinguishable. Cost: 390s against 21s
# at half resolution, so roughly 26 minutes a run at full resolution.
#
# THE REASON, which is the part worth keeping. The kernel is anisotropic only
# where sigma is a large fraction of r. At our scales it never is:
#
#     sigma 1.25 px at 1.05 R  ->  0.110 deg      sigma 40 px at 1.05 R -> 3.5 deg
#     sigma 1.25 px at 3.40 R  ->  0.034 deg      sigma 40 px at 3.40 R -> 1.1 deg
#
# An isotropic Gaussian of the same sigma covers the same arc to within
# (sigma/r)^2 -- 0.4% at the worst point in our ladder, 4e-6 at the finest. The
# two kernels are numerically almost the same object everywhere we use them.
# ACHF's shape only separates from isotropic at sigma of several hundred pixels,
# which is large-scale structure, not the fine detail this was reached for.
#
# What this does NOT reject: ACHF as its authors ship it, which has 38 tuned
# parameters and a "nonlinearity in the use of filtered images" (thesis p.68)
# that no source specifies. It rejects the kernel SHAPE as a drop-in for ours,
# at our scales, which is what the reading of the literature suggested trying.
# ---------------------------------------------------------------------------


def prominence_mask(wd, geo, shape, r, R, pct=99.0, grow=8, rmax=1.35,
                    progress=None):
    """Pixels to EXCLUDE from the partial convolution, beyond the disc itself.

    Partial (normalized, incomplete) convolution is already how every masked
    filter here estimates a local mean -- (w.f * C) / (w * C), with the mask
    convolved by the same kernel. What was missing is what goes IN the mask.
    The published rule is "Moon, proms, stars should be 0"; ours was the Moon alone.

    Why prominences matter more than their size suggests: S, the local standard
    deviation, is MGN's DIVISOR. A prominence is the brightest thing in the
    frame and sits hard against the limb, so every coronal pixel within a kernel
    of one has its contrast divided by a sigma that the prominence set. Masking
    it out gives that annulus its own contrast back.

    MEASURED on the reference bracket, with the limb split by azimuth into rays
    that contain a prominence and rays that do not. The second column is the
    control and it is in the same run: only the near column moves, so this is
    the prominences and not a generic consequence of masking more.

        pct grow  mask %ring   1.02-1.15 near/away   1.15-1.40 near/away
         99   2      1.60%       +6.8% /  +0.2%        -0.0% / +0.2%
         99   5      2.63%      +10.8% /  +0.2%        -0.2% / +0.3%
         99   8      3.73%      +20.2% /  +0.3%        -0.3% / +0.5%   <- shipped
         98   5      5.23%      +24.9% /  +0.3%        +0.6% / +0.4%
         97   5      8.00%      +34.1% /  +0.4%        +4.0% / +0.3%
         99  12      5.27%      +31.8% /  +0.7%        -0.5% / +0.9%

    Two things that table says and a single number would have hidden. The effect
    is confined to 1.02-1.15 R -- past that it is nothing until the mask gets
    large. And it does not saturate: mask more, gain more, with no natural stop.
    So the size is a TRADE, not an optimum -- corona contrast against pixels
    flattened to 0.5 -- and 99/8 is a conservative point on it, not a maximum.
    Anyone is free to move it; the cost of moving it is in the third column.

    STARS ARE NOT MASKED. The published rule lists them, and the same argument applies, but
    the 2026 brackets have none to mask yet -- so there is nothing here to
    measure against and nothing is claimed. A star mask belongs with the first
    frame that actually shows stars.

    Returns None when the H-alpha tier was not stacked, in which case callers
    keep the disc-only mask and behave exactly as before.
    """
    # THE 0.24 PROMINENCE LAYER: the layers are built on the corona with the
    # prominence light already taken out (promlayer.clean_corona), so there is
    # nothing to exclude -- and an exclusion mask is exactly the edge the
    # partial-convolution masks used to draw round every prominence.
    from .promlayer import layer_mode as _lm
    if _lm() and os.path.exists(os.path.join(wd, "corona_lum.npy")):
        return None
    p = os.path.join(wd, "prom_rgb.npy")
    if not os.path.exists(p):
        return None
    try:
        prgb = np.nan_to_num(np.load(p).astype(np.float32), nan=0.0,
                             posinf=0.0, neginf=0.0)
        red = _pgauss(prgb[:, :, 0], 2) / np.maximum(
            _pgauss(0.5 * (prgb[:, :, 1] + prgb[:, :, 2]), 2), 1e-3)
        del prgb
        # prom_rgb is a half-res single tier; upsample onto the layer grid
        m = _fit(red.repeat(2, 0).repeat(2, 1), shape)
        # Never mask beyond the limb ring: a threshold on redness alone would
        # start eating red-biased sky far out, where there is no prominence to
        # exclude and the corona is all we have.
        ring = (r > R) & (r < rmax * R)
        if ring.sum() < 1000:
            return None
        # AN ABSOLUTE FLOOR AS WELL AS THE PERCENTILE.
        #
        # A bare percentile ALWAYS FIRES. On a bracket with no prominences to
        # speak of it flags the reddest 1% of the ring -- which is noise and
        # ordinary corona -- and the 8 px dilation turns that into a scatter of
        # patches. On one test set the real H-alpha gate, which does have
        # an absolute threshold, finds 349 px outside the disc; this mask was
        # punching out 11000, about 32x more. Those holes printed as a row of
        # smooth blobs in an arc below the Moon once the recipe's step 4 zeroed the
        # masks inside them (0.22.71) -- and as high-contrast smudges before it.
        #
        # So require the redness to be a genuine outlier against the corona's
        # own, the same way the prominence gate does, AND keep the percentile as
        # a cap so a frame full of prominences cannot mask half the ring. When
        # there is nothing red enough, the floor wins and nothing is masked --
        # which is the correct answer, not a fallback.
        _mr = m[ring]
        _med = float(np.median(_mr))
        _sig = 1.4826 * float(np.median(np.abs(_mr - _med))) + 1e-9
        _floor = _med + 6.0 * _sig
        _pctv = float(np.percentile(_mr, pct))
        out = ring & (m > max(_pctv, _floor))
        if progress is not None:
            progress.log(
                f"  prominence mask: redness median {_med:.2f}, "
                f"floor {_floor:.2f}, p{pct:g} {_pctv:.2f} "
                f"({'floor' if _floor > _pctv else 'percentile'} used), "
                f"{int(out.sum()) / 1e3:.1f}k px pre-dilation", None)
        # ...and the merge-based detection (promlayer.detect, 0.23.10 lab): the
        # redness above reads ONE fast tier and missed 9 of the 15 prominences
        # on the reference set, the 52 px one at 68 deg among them. Union, so
        # nothing either finds is lost.
        try:
            from . import promlayer as _pl
            _nd = _pl.detect(wd, geo, shape)
            if _nd is not None:
                _add = ring & (_nd > 0.3) & ~out
                if progress is not None and _add.any():
                    progress.log(f"  prominence mask: +{int(_add.sum()) / 1e3:.1f}k px "
                                 f"from merge-based detection", None)
                out = out | (ring & (_nd > 0.3))
        except Exception:
            pass
        if grow > 0:
            out = ndimage.binary_dilation(out, iterations=int(grow)) & ring
        return out if out.any() else None
    except Exception:
        return None


def fnrgf_robust(lum, r, cy, cx, r0, order=6, na=1440, rmax=None,
                 atte_ave=0.0, atte_dev=0.0, var_floor=0.3, sd_smooth=1.0,
                 noise_var=None, noise_frac=0.0, mask=None, impulse=3,
                 dr=None, R_ref=None, dense=True):
    """Fourier Normalizing Radial Gradient Filter (Druckmullerova et al. 2011).

    The Fourier order is reduced as a ring leaves the frame: fitting 13 free
    coefficients to a short covered arc oscillates wildly and jumps from ring to
    ring, which is what produced the concentric arc artifacts in the outer
    field. Coverage-matched order plus ridge damping of the higher harmonics
    keeps consecutive rings consistent.

    THE RING ARTIFACT, AND THE AUTHOR'S OWN ACCOUNT OF IT. Druckmullerova's
    doctoral thesis p.81 says this filter produces "visible rings (like on a
    gramophone disk) ... caused by the fact that there is no connection between
    the processing of one Sun-centered ring and the neighboring one. Each circle
    is processed separately. If there is significant impulse noise in the image
    (especially more faulty pixels next to each other) or if there is a very
    high-contrast structure such as a prominence, it affects the trigonometric
    polynomial for the whole circle."

    Two named causes, and `mask` and `impulse` are one each.

    `mask` (True = exclude) is for the prominence. IRLS with a Huber weight only
    DOWN-weights it: the weight is 1/max(u,1), so a 10 sigma outlier still enters
    at 0.2, and a prominence is not one outlier but a contiguous arc of them on
    exactly the inner rings where the artifact shows. We already build
    `prominence_mask` for the partial convolution; this hands it the same one.

    `impulse` is an azimuthal median over the ring SAMPLES, applied to the fit
    only. Her own remedy is a one-pass median on the whole input image, which she
    applies before FNRGF in both space-based examples in the thesis (p.86). Doing
    that here would cost real resolution -- this pipeline resolves to about 1.4 px
    and the input is already hot-pixel-repaired and denoised. Filtering the ring
    samples instead removes an impulse from the BACKGROUND MODEL, which is the
    thing the thesis says it corrupts, and leaves the numerator untouched, so no
    resolution is lost anywhere. 0 disables it."""
    H, W = lum.shape
    if rmax is None:
        rmax = int(np.hypot(max(cy, H - cy), max(cx, W - cx))) + 8
    nr = rmax - r0
    ang = np.linspace(0, 2 * np.pi, na, endpoint=False)
    ca, sa = np.cos(ang), np.sin(ang)
    cols = [np.ones(na)]
    for m in range(1, order + 1):
        cols += [np.cos(m * ang), np.sin(m * ang)]
    Adm = np.stack(cols, axis=1)
    # ridge weights: damp higher harmonics, leave the mean free
    ridge = np.zeros(2 * order + 1)
    for m in range(1, order + 1):
        ridge[2 * m - 1] = ridge[2 * m] = 1e-3 * m * m
    # PER-HARMONIC ATTENUATION, applied when the polynomial is EVALUATED, with
    # SEPARATE series for the mean and the standard deviation. That is how
    # the method's published reference implementation does it (per-harmonic
    # attenuation of the Fourier terms) and the thesis says why a hard cutoff will not do:
    # "The necessity to treat information on different spatial frequencies in
    # a different manner was inevitable." It also gives the constraint -- the
    # deviation series must not out-run the mean series -- and the failure mode
    # of pushing the mean series too far: "artificial brightenings in
    # low-contrast parts of the image ... false glimmers of the higher-order
    # sine and cosine functions."
    #
    # `atte_*` is the linear decrement per harmonic; 0 keeps a hard cutoff at
    # `order` with the ridge alone, which is what shipped up to 0.22.28.
    _ka = np.arange(order + 1)
    def _att(step):
        v = np.clip(1.0 - step * _ka, 0.0, 1.0) if step else np.ones(order + 1)
        out = np.ones(2 * order + 1)
        out[0] = v[0]
        for m in range(1, order + 1):
            out[2 * m - 1] = out[2 * m] = v[m]
        return out
    att_a, att_d = _att(atte_ave), _att(atte_dev)
    L = np.log10(np.clip(lum, 1.0, None))
    mu_g = np.zeros((nr, na), np.float32)
    sd_g = np.zeros((nr, na), np.float32)
    cov_r = np.zeros(nr, np.float32)
    n_masked = np.zeros(nr, np.int32)
    v_g = np.zeros((nr, na), np.float32)
    sg_r = np.full(nr, 1e-6, np.float32)
    dead = np.zeros(nr, bool)
    _dm_cache = {}
    for i in range(nr):
        rad = r0 + i
        # DENSE (audit 2026-10-10, D4): one sample per px of arc instead of a
        # fixed 1440 -- which was 12 % of the pixels at 3 R, so the fit there
        # was noisier than the ring it normalises and left residual arcs. The
        # trend and the variance are still evaluated on the `na` grid.
        if dense and int(2 * np.pi * rad) > na:
            # capped at 4x: beyond that the fit is already far below the
            # ring's own noise, and the cost grows with the sample count
            nai = min(int(2 * np.pi * rad), 4 * na)
            if nai not in _dm_cache:
                angi = np.linspace(0, 2 * np.pi, nai, endpoint=False)
                colsi = [np.ones(nai)]
                for m in range(1, order + 1):
                    colsi += [np.cos(m * angi), np.sin(m * angi)]
                _dm_cache = {nai: (angi, np.cos(angi), np.sin(angi),
                                   np.stack(colsi, axis=1))}
            angi, cai, sai, Ai = _dm_cache[nai]
        else:
            nai, angi, cai, sai, Ai = na, ang, ca, sa, Adm
        # limb-relative near the limb (audit A5), see limb_rel
        _dd = _limb_dr(dr, angi, rad, R_ref if R_ref else r0)
        ys = cy + (rad + _dd) * sai
        xs = cx + (rad + _dd) * cai
        ok = (ys >= 0) & (ys <= H - 1) & (xs >= 0) & (xs <= W - 1)
        if mask is not None:
            # Sample the mask on the same ring. `> 0.5` after order-0 lookup, so
            # a sample is dropped only when it lands ON a masked pixel.
            _mk = ndimage.map_coordinates(
                mask.astype(np.uint8),
                [np.clip(ys, 0, H - 1), np.clip(xs, 0, W - 1)],
                order=0, mode="nearest")
            _keep = _mk < 1
            # Never let the mask starve a ring: if it would take more than half
            # the covered arc, the fit is worse off without those samples than
            # with them, and the Huber weight is the fallback it always was.
            if int((ok & _keep).sum()) >= max(24, int(0.5 * ok.sum())):
                ok = ok & _keep
                n_masked[i] = int((~_keep).sum())
            del _mk, _keep
        nok = int(ok.sum())
        cov = nok / float(nai)
        cov_r[i] = cov
        if nok < 24:
            dead[i] = True
            mu_g[i] = mu_g[i - 1]
            v_g[i] = v_g[i - 1]
            sg_r[i] = sg_r[i - 1]
            continue
        # order the covered arc can actually support
        o = int(np.clip(np.floor(order * cov * 1.2), 0, order))
        while o > 0 and nok < 12 * (2 * o + 1):
            o -= 1
        nc = 2 * o + 1
        A = Ai[ok][:, :nc]
        Afull = Adm[:, :nc]
        rg = np.diag(ridge[:nc])
        v = ndimage.map_coordinates(L, [ys[ok], xs[ok]], order=1)
        if impulse and nok >= 3 * int(impulse):
            # Circular median along the ring, on the FIT SAMPLES only. `wrap` is
            # correct just when the whole ring is covered; on a partial arc the
            # two ends are not neighbours. The window scales with the sample
            # density so it stays the same length of arc as at 1440 samples.
            _imp = max(int(impulse), int(round(impulse * nai / float(na))))
            v = ndimage.median_filter(
                v, size=_imp,
                mode=("wrap" if nok == nai else "nearest"))
        # IRLS with a soft Huber weight rather than hard sigma-clipping: a hard
        # keep/reject mask flips between neighbouring rings as a streamer drifts
        # across the threshold, and each flip steps the fitted background --
        # which is what drew the thin concentric arcs beside bright streamers.
        w = np.ones(nok)
        coef = None
        sg = 1e-6
        res = np.zeros(nok)
        for _ in range(4):
            Aw = A * w[:, None]
            coef = np.linalg.solve(Aw.T @ A + rg * nok, Aw.T @ v)
            res = v - A @ (coef * att_a[:nc])
            sg = max(1.4826 * np.median(np.abs(res)), 1e-6)
            u = np.abs(res) / (2.0 * sg)
            w = 1.0 / np.maximum(u, 1.0)
        mu_g[i] = Afull @ (coef * att_a[:nc])
        r2 = np.clip(res, -4 * sg, 4 * sg) ** 2
        Aw = A * w[:, None]
        coef2 = np.linalg.solve(Aw.T @ A + rg * nok, Aw.T @ r2)
        # THE FLOOR ON THE NORMALISING VARIANCE.
        # Ours is RELATIVE to the local robust scale `sg`, so in the inner
        # corona -- where `sg` is large because the residual there is full of
        # real structure -- the floor rises with the signal and divides that
        # structure back out. Lowering it is not the answer either: a relative
        # floor can collapse toward zero where the fit happens to be very good,
        # and then the division blows up (measured: flat grey with blown
        # blobs). The published reference implementation does neither. It ADDS an absolute noise
        # variance, estimated once from the outermost rings
        # (EstimateAdditiveNoiseRing), which cannot rise with the signal and
        # cannot collapse to zero.
        #
        # THE MAGNITUDE, because the name is misleading. Vn is NOT the image's
        # noise variance -- it is the variance of a small amount of ARTIFICIAL
        # noise added on top (thesis eqs. 6.11-6.13, sqrt(S^2 + Vn)). Thesis
        # p.83: sqrt(Vn) is "about 10 to 15 percent of the standard deviation of
        # the noise originally contained in the image", which is 1-2% of that
        # noise's VARIANCE, not 100% of it. Estimated as the median of the
        # segment standard deviations over the 10 outermost processed rings. She
        # is also explicit that the opposite -- SUBTRACTING the noise variance,
        # as her own 2011 paper published -- is "a misleading idea" that gives
        # "infinite amplification" wherever the image is noise alone.
        v_g[i] = Afull @ (coef2 * att_d[:nc])
        sg_r[i] = sg
    # THE NORMALISING VARIANCE, chosen here rather than in the loop because the
    # published estimator needs the whole radial range before it can be formed.
    if noise_frac and noise_frac > 0:
        # Her estimator: the median of the segment standard deviations over the
        # 10 OUTERMOST processed rings, with sqrt(Vn) a fixed fraction of it.
        # `sg_r` is the robust scale of the residual after the fitted mean is
        # removed, in the same log10 units as the variance -- in the outer field
        # that residual IS the noise, which is what she is after.
        _use = np.flatnonzero(cov_r >= 0.35)
        _tail = _use[-10:] if _use.size else np.arange(max(nr - 10, 0), nr)
        _sig_n = float(np.median(sg_r[_tail])) if _tail.size else 0.0
        _Vn = (float(noise_frac) * _sig_n) ** 2
        # HER TERM IS AN ADDITION TO OUR FLOOR, NOT A REPLACEMENT FOR IT, and
        # this was measured the wrong way round first. Her S^2 is the variance
        # of PIXEL VALUES in a segment, which is never near zero. Ours is the
        # fitted variance of the RESIDUAL after a robust order-6 fit, which goes
        # to zero wherever the fit is good -- and sqrt(Vn) at 10% of the outer
        # noise is 1% of its variance, nowhere near large enough to floor that.
        # Dropping the floor for her term alone inflated the inner corona's
        # spread ninefold on the reference bracket: the division blowing up,
        # which is exactly what the floor exists to prevent. Keep both.
        var = np.maximum(v_g, (var_floor * sg_r[:, None]) ** 2) + _Vn
        fnrgf_robust.last_noise = (_sig_n, _Vn, len(_tail))
    elif noise_var is not None:
        var = np.maximum(v_g, 0.0) + float(noise_var)
        fnrgf_robust.last_noise = (float("nan"), float(noise_var), 0)
    else:
        var = np.maximum(v_g, (var_floor * sg_r[:, None]) ** 2)
        fnrgf_robust.last_noise = None
    sd_g = np.sqrt(np.maximum(var, 0.0)).astype(np.float32)
    fnrgf_robust.last_masked = int((n_masked > 0).sum())
    fnrgf_robust.last_dead = int(dead.sum())
    # Smooth the background model along radius. It has to be smooth by
    # construction -- real radial structure belongs in the residual, not in the
    # model -- so smooth hard, and harder still further out (where the corona
    # varies slowly) and wherever coverage is poor and the fit is shakier.
    rr_ax = (r0 + np.arange(nr)).astype(np.float32)
    far = np.clip((rr_ax - 2.0 * r0) / (2.0 * r0), 0, 1)
    poor = 1.0 - np.clip((cov_r - 0.35) / 0.35, 0, 1)
    blend = np.maximum(far, poor)[:, None].astype(np.float32)
    mu_g = (1 - blend) * _pgauss(mu_g, (4, 0)) + \
        blend * _pgauss(mu_g, (30, 0))
    sd_g = (1 - blend) * _pgauss(sd_g, (10 * sd_smooth, 0)) + \
        blend * _pgauss(sd_g, (40 * sd_smooth, 0))
    theta = np.arctan2(np.arange(H, dtype=np.float32)[:, None] - cy,
                       np.arange(W, dtype=np.float32)[None, :] - cx)
    tidx = (theta % (2 * np.pi)) / (2 * np.pi) * na
    ridx = np.clip(r - r0, 0, nr - 1)
    mu_map = ndimage.map_coordinates(mu_g, [ridx.ravel(), tidx.ravel()],
                                     order=1, mode="nearest").reshape(H, W)
    sd_map = ndimage.map_coordinates(sd_g, [ridx.ravel(), tidx.ravel()],
                                     order=1, mode="nearest").reshape(H, W)
    return (L - mu_map) / np.maximum(sd_map, 1e-4)


def _ss(x):
    """smootherstep-ish ease, for feathering masks without visible edges"""
    return x * x * (3.0 - 2.0 * x)


def limb_radius_map(prof, r_shape, cy, cx, extra=0.0):
    """Sample a per-azimuth limb radius profile onto the image grid."""
    prof = np.asarray(prof, np.float32)
    na = len(prof)
    H, W = r_shape
    th = np.arctan2(np.arange(H, dtype=np.float32)[:, None] - cy,
                    np.arange(W, dtype=np.float32)[None, :] - cx)
    tidx = (th % (2 * np.pi)) / (2 * np.pi) * na
    pr = np.concatenate([prof, prof[:1]])
    out = ndimage.map_coordinates(pr, [tidx.ravel()], order=1,
                                  mode="nearest").reshape(H, W)
    return out + np.float32(extra)


def _fit(a, shape):
    """Crop or edge-pad a 2-D array to exactly `shape`.

    Binning/decimation steps below round the image size down to a multiple of
    the bin factor; sensors whose height or width is not such a multiple (e.g.
    3708 rows, 3708 % 8 == 4) would otherwise hand back an array a few pixels
    short of the layer grid."""
    h, w = shape
    a = a[:h, :w]
    if a.shape[0] < h or a.shape[1] < w:
        a = np.pad(a, ((0, max(0, h - a.shape[0])), (0, max(0, w - a.shape[1]))),
                   mode="edge")
    return a


def resolution_floor(L, r, R, lo=1.3, hi=3.0):
    """The smallest filter scale this image actually resolves, in pixels.

    MGN's finest scales were fixed at 1.25 and 2.5 px. That is a statement about
    a sensor and a lens, not about eclipses: at 1.79 arcsec/px behind a long telephoto
    those scales sit near the optical limit, but at 3.19 arcsec/px behind a
    short consumer zoom -- whose real resolution is 3-4 px -- they sit entirely
    below anything the optics delivered, so they can only amplify noise. On that
    dataset the pixel-scale band carried 9.6% of the local mean against 1.9-2.7%
    for the bands where the real structure lives.

    Measured rather than assumed: band-pass sd falls as ~1/s for white noise and
    more slowly for real structure, so the scale where the log-log slope stops
    looking like noise is where the data starts. Returns a floor, never a
    ceiling -- it can only push the ladder coarser than it already is.
    """
    m = (r > lo * R) & (r < hi * R)
    if int(m.sum()) < 20000:
        return 1.25
    ss = np.array([1.0, 1.4, 2.0, 2.8, 4.0, 5.6])
    prev = L
    sd = []
    for s in ss:
        cur = _pgauss(L, float(s))
        sd.append(float((prev - cur)[m].std()))
        prev = cur
    sd = np.maximum(np.array(sd), 1e-12)
    # local log-log slope; white noise gives about -1, structure is shallower
    sl = np.diff(np.log(sd)) / np.diff(np.log(ss))
    for i, v in enumerate(sl):
        if v > -0.7:
            return float(ss[i])
    return float(ss[-1])


def scale_ladder(top, floor, n=6, min_ratio=1.6):
    """n log-spaced scales up to `top`, none finer than `floor`.

    BUILD 29: when halving down from `top` runs below the floor, the ladder is
    spaced EVENLY (geometrically) from the floor to the top instead of
    clamping the finest scale onto the floor. Clamping left a near-duplicate
    pair whenever the floor fell just under a halving step -- 1.4 and 1.84 px
    on one test set (R 458) -- so one fine scale was counted twice and the
    3-scale fine layer was mostly pixel noise (measured signal/noise of the
    radially coherent structure 0.41; evenly spaced 1.4/2.6/4.7 px: 0.53, the
    finest scale kept). With fewer scales than n the ratio stays >= min_ratio.
    Sets whose halving never reaches the floor are unchanged."""
    top = float(max(top, floor * 2.0))
    if top / 2.0 ** (n - 1) < float(floor):
        k = n
        while k > 2 and (top / float(floor)) ** (1.0 / (k - 1)) < min_ratio:
            k -= 1
        q = (top / float(floor)) ** (1.0 / (k - 1))
        return tuple(float(floor) * q ** i for i in range(k))
    out, s = [], top
    for _ in range(n):
        out.append(s)
        s /= 2.0
    out = sorted(max(float(x), float(floor)) for x in out)
    # collapse the ones the floor merged together
    ded = [out[0]]
    for x in out[1:]:
        if x > ded[-1] * 1.15:
            ded.append(x)
    return tuple(ded)


def _deband(layer, r, valid, cy=None, cx=None, r0=None, order=6, dr=None, R_ref=None):
    """Remove residual radial trend from a detail layer, allowing the trend to
    vary slowly AROUND the disc as well as with radius.

    A normalized detail layer should have no radial trend, so whatever survives
    is filter residue -- most visibly a rim just outside the limb, where the
    radial pre-flattening is least accurate because the profile is steepest.

    This used to subtract the azimuthal MEAN profile, which removes a perfect
    ring and nothing else. The rim is not a perfect ring: it is produced by the
    local radial gradient, so it is strongest where the corona is brightest and
    weakest on the dark sides. Measured on the reference layer, the mean-only
    version left the rim's variation around the disc completely untouched
    (0.0140, identical before and after) while an azimuthal fit removes it.

    The ORDER is set by where the two things live in azimuth, which is measured
    rather than guessed. On the reference layer the rim is a low-order pattern
    -- m=1 and m=2 alone carry 63% of it, m<=6 carries 82% -- while coronal
    structure at 2R peaks at m=21 (17-degree features) with 80% of its power
    above m=6. They barely overlap, so:

        order  rim removed  streamer power kept
          2       31%             100%
          6       44%             100%
          8       46%              98%
         12       48%              90%

    Order 6 is where the rim stops giving way for free. Order 2 (used in 0.9.1)
    left more than a third of the rim behind, which showed as a halo surviving
    on some sides of the disc and not others -- exactly the m=1/m=2 asymmetry.

    Note this is NOT the order used to pre-flatten the image before MGN: that
    stays at 2, because its job is to remove the corona's envelope without
    touching the structure MGN then has to find.
    """
    base = float(np.mean(layer[valid]))
    if cy is None or cx is None or r0 is None or order < 1:
        trend = radial_profile_map(layer, r, valid)
    else:
        trend = fourier_background(layer, r, cy, cx, int(r0), order=order,
                                   smooth=2.0, dense=True, dr=dr, R_ref=R_ref)
    out = layer - trend + base
    return np.where(valid, out, 0.5).astype(np.float32)


def _soft_norm(x, mask, p_lo=0.5, p_hi=99.7, gain=1.6):
    lo, hi = np.percentile(x[mask], p_lo), np.percentile(x[mask], p_hi)
    return 0.5 + 0.5 * np.tanh(gain * ((x - lo) / max(hi - lo, 1e-6) - 0.5))


PCONV_BUILD = 15     # 15 = masks rebuilt on the build-13 master after the recipe-15 revert (2026-10-08); bump to force a rebuild of cached masks; 13 = log base no longer clipped (see below); 8 = arc-length
                    # tangential sigma + second-order NC at the limb (0.23.6);
                    # 9 = pixel-centred fit basis; 10 = raw base + radial
                    # smoothing of the masks (0.23.7); 11 = long-window gate;
                    # 12 = prominence patches filled
# RADIAL SMOOTHING OF EACH MASK, in units of its own scale (0 = off). Coronal
# structure is radially coherent over many times the mask scale; photon noise
# is not. A Gaussian along the radius, sigma = PCONV_RADIAL x scale, cuts the
# noise in the 2 px mask to about 0.2x and leaves a radial thread whole.
# Measured on the reference set's far field (3.4-4.1 R): 2 px mask noise 0.19x,
# 4 px 0.14x, structure in the mid corona (1.5-2.5 R) after the 3-sigma
# threshold UP from 0.016 to 0.020 display units because less of it now falls
# under the threshold. The cost is the known artefact of every radially
# elongated kernel -- noise that survives is drawn out into faint radial hair
# -- which is why the factor is small and overridable:
# ECLIPSEFORGE_PCONV_RADIAL=<factor>, 0 to switch it off for an A/B.
# OFF BY DEFAULT since the test that settled 0.23.7: with the raw base, no
# threshold and the 2 px mask off, the partial-convolution chain on the reference set looks like
# the published slide at half size, and the smoothing's radial texture was the thing
# that did not. Kept as an opt-in for full-resolution exports.
PCONV_RADIAL = 0.0
# THE LONG-WINDOW GATE (build 11). Coronal structure is coherent along the
# radius for hundreds of pixels; the noise that survives the threshold after
# the 2x smoothing is coherent for about one smoothing length, and drawn out
# by it into faint radial hair -- the "small stripes" in the far field at a
# threshold of 1.85. Detection and display are therefore separated: each mask
# is ALSO smoothed with a much longer radial window (PCONV_GATE_LEN x scale),
# where noise falls a further 2x and a thread does not, and the displayed mask
# is multiplied by a soft gate on that long-window z:
#     g = clip((|z_long| - PCONV_GATE) / PCONV_GATE, 0, 1)
# Measured on the reference set's build-10 masks (masks-only view, display
# units, gain 0.1): threshold 1.85 alone gives inner/mid/far 0.083/0.041/0.035
# with the far field all hair; threshold 3 gives 0.071/0.032/0.006 and loses
# the mid corona; threshold 1.85 with the gate gives 0.076/0.035/0.004 --
# the mid corona of the first and the far field of the second.
# ECLIPSEFORGE_PCONV_GATE=<z> (0 = off), ECLIPSEFORGE_PCONV_GATE_LEN=<factor>.
PCONV_GATE = 2.5
PCONV_GATE_LEN = 8.0


def _radial_median(a, r, valid, nb, smooth=5):
    """Azimuthal median of `a` at each integer radius, lightly smoothed."""
    ri = np.clip(r.astype(np.int32), 0, nb - 1)
    v = ri[valid]
    av = np.asarray(a, np.float32)[valid]
    o = np.argsort(v, kind="stable")
    v, av = v[o], av[o]
    e = np.searchsorted(v, np.arange(nb + 1))
    prof = np.full(nb, np.nan, np.float32)
    for i in range(nb):
        s = av[e[i]:e[i + 1]]
        if s.size:
            prof[i] = float(np.median(s))
    # Empty bins -- inside the Moon, and the odd gap -- take the NEAREST valid
    # value. They used to take zero (or whatever the previous bin held), and
    # the 5-bin smoothing below then dragged that zero into the first two or
    # three valid bins outside the disc mask, so exactly the radii where the
    # collar is largest were the ones it under-subtracted.
    ok = np.isfinite(prof)
    if ok.any():
        prof = np.interp(np.arange(nb), np.flatnonzero(ok), prof[ok]).astype(np.float32)
    else:
        prof[:] = 0.0
    return ndimage.uniform_filter1d(prof, smooth, mode="nearest")


def _mask_bias(m, r, valid, R, lo=1.05, hi=1.30):
    """The mask's own MEAN over a near-limb shell, in units of its own rms.

    This is the number that measures the featureless collar: a mask is supposed
    to carry azimuthal structure about zero, so a large mean is an offset the
    picture will render as a smooth bright or dark ring with nothing in it.
    """
    sel = valid & (r > lo * R) & (r < hi * R)
    if sel.sum() < 100:
        return 0.0
    v = np.asarray(m, np.float32)[sel]
    sd = float(np.std(v))
    return float(np.mean(v) / sd) if sd > 1e-12 else 0.0


def _deradial(m, r, valid):
    """Remove the mask's azimuthal median at each radius.

    THE FEATURELESS COLLAR AROUND THE MOON, AND WHY IT IS THERE.

    Partial convolution stops the black disc leaking into the blur, which is
    what it is for and it does it. What it cannot fix is that at a radius just
    outside the limb the kernel is ONE-SIDED: every valid sample lies further
    out, where the corona is fainter, so the local mean sits below the centre
    pixel and the residual comes out systematically POSITIVE. On a profile as
    steep as an eclipse corona at 1.05 R that offset is large, smooth, and
    purely a function of radius -- a bright ring with no structure in it.

    Measured on a synthetic with the reference bracket's geometry, as the
    mask's mean over a shell divided by its own rms (so 1.0 means the offset is
    as large as all the real structure put together):

        shell        32 px mask   after this
        1.03-1.08 R     +6.97       +0.55
        1.08-1.15 R     +4.85       -0.01
        1.15-1.30 R     +2.18       -0.04
        1.70-2.50 R     -0.28       -0.10

    and the structure survives: rms kept is 86%, 75%, 88%, 100% in those
    shells, and 100% on the 2 px mask, which barely had the artifact.

    Two other fixes were tried and are worse. Flattening the image by its
    radial profile BEFORE filtering (what MGN does) gets the ratio to about
    -1.8, four times better than nothing but still a visible ring. Odd
    reflection of the polar image at the disc edge, so the kernel is two-sided,
    is far worse at -3.4 to -6.6: it turns the residual structure at the
    boundary into a mirrored copy of itself.

    Why this one is safe: the artifact is a function of radius ALONE, and so is
    what this removes. The partial-convolution masks exist to carry the azimuthal structure --
    streamers, threads -- which is untouched. A genuinely radially-symmetric
    feature is not a streamer, and the radial profile is already the envelope's
    job and the radial-flatten control's.
    """
    nb = int(r.max()) + 2
    prof = _radial_median(m, r, valid, nb)
    return (np.asarray(m, np.float32)
            - np.interp(r, np.arange(nb, dtype=np.float32), prof
                        ).astype(np.float32))


def along_gate(L, r, cy, cx, R, win_R=0.015, lo=0.08, hi=0.45):
    """How filament-like each neighbourhood is, 0..1, for the along-filament
    smoothing. Structure tensor of the background-removed log luminance,
    rotated into the radial/tangential frame: coherence (one orientation
    dominates) times radial-ness (the gradient is across the radius, i.e. the
    structure runs along it). Computed at half size, in Cartesian pixels.
    Mapped lo..hi -> 0..1 so pure noise (about 0.05) gives 0 and a clear
    filament (0.4 and up) gives the full smoothing."""
    k = 2
    Ls = ndimage.zoom(np.asarray(L, np.float32), 1.0 / k, order=1)
    cy2, cx2, R2 = cy / k, cx / k, R / k
    h, w = Ls.shape
    yy = np.arange(h, dtype=np.float32)[:, None] - cy2
    xx = np.arange(w, dtype=np.float32)[None, :] - cx2
    rr = np.maximum(np.sqrt(yy * yy + xx * xx), 1.0)
    ur, vr = yy / rr, xx / rr
    F = Ls - _pgauss(Ls, 20.0 / k)
    Fb = _pgauss(F, 1.0)
    gy, gx = np.gradient(Fb)
    gr = gy * ur + gx * vr
    gt = -gy * vr + gx * ur
    del F, Fb, gy, gx, ur, vr
    sw = win_R * R2
    Jrr = _pgauss(gr * gr, sw)
    Jtt = _pgauss(gt * gt, sw)
    Jrt = _pgauss(gr * gt, sw)
    del gr, gt
    tr = Jrr + Jtt
    disc = np.sqrt(np.maximum((Jrr - Jtt) ** 2 + 4.0 * Jrt * Jrt, 0.0))
    coh = np.where(tr > 1e-14, disc / np.maximum(tr, 1e-14), 0.0)
    radial = np.clip((Jtt - Jrr) / np.maximum(tr, 1e-14), 0.0, 1.0)
    g = np.clip((coh * radial - lo) / (hi - lo), 0.0, 1.0).astype(np.float32)
    del Jrr, Jtt, Jrt, tr, disc, coh, radial
    g = _pgauss(g, 2.0)
    # back to full size, nearest radius: bilinear zoom of a smooth field
    out = ndimage.zoom(g, (r.shape[0] / g.shape[0], r.shape[1] / g.shape[1]), order=1)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def polar_radial_smooth(masks, w, cy, cx, sig_r, band=384, progress=None):
    """Gaussian-smooth each mask ALONG THE RADIUS, partial under `w`.

    masks  list of float32 images (the unsharp masks)
    w      1 on the corona, 0 on the Moon / prominences / outside
    sig_r  one radial sigma per mask, in pixels

    Same polar grid and band scheme as polar_partial_blur; each band is warped
    once, filtered along its radial axis with mode "nearest", and warped back.
    The normalisation by the smoothed weight keeps the Moon's edge from leaking
    into the first pixels outside it, exactly as in the partial blur. The
    tangential axis is untouched: this is the one direction in which coronal
    structure and noise differ, and it is the only one that is smoothed.
    """
    H, W = masks[0].shape
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    rc = np.sqrt(yy * yy + xx * xx)
    tc = np.arctan2(yy, xx)
    rmax = float(rc.max()) + 1.0
    nr = int(np.ceil(rmax))
    nth = int(np.ceil(2.0 * np.pi * rmax))
    dth = 2.0 * np.pi / nth
    tcol = (np.mod(tc, 2.0 * np.pi) / dth).astype(np.float32)
    del tc, yy, xx
    outs = [np.zeros((H, W), np.float32) for _ in masks]
    pad = int(np.ceil(4.0 * max(sig_r))) + 2
    th = (np.arange(nth, dtype=np.float32) * dth)
    cth, sth = np.cos(th), np.sin(th)
    del th
    edges = [0]
    while edges[-1] < nr:
        edges.append(min(nr, max(edges[-1] + 96, int(edges[-1] * 1.25)),
                         edges[-1] + 512))
    nb = len(edges) - 1
    for bi in range(nb):
        r0, r1 = edges[bi], edges[bi + 1]
        a0, a1 = max(0, r0 - pad), min(nr, r1 + pad)
        ra = np.arange(a0, a1, dtype=np.float32)
        crd = np.stack([cy + ra[:, None] * sth[None, :],
                        cx + ra[:, None] * cth[None, :]])
        sel = (rc >= r0) & (rc < r1)
        if not sel.any() or not (w[sel] > 0).any():
            del crd
            continue
        WW = ndimage.map_coordinates(w, crd, order=1, mode="nearest")
        dst = np.stack([(rc[sel] - a0).astype(np.float32), tcol[sel]])
        for k, (m, sg) in enumerate(zip(masks, sig_r)):
            MW = ndimage.map_coordinates(m * w, crd, order=1, mode="nearest")
            num = ndimage.gaussian_filter1d(MW, sg, axis=0, mode="nearest")
            den = ndimage.gaussian_filter1d(WW, sg, axis=0, mode="nearest")
            S = num / np.maximum(den, 1e-4)
            outs[k][sel] = ndimage.map_coordinates(S, dst, order=1, mode="nearest")
            del MW, num, den, S
        del crd, WW, dst, sel
        if progress is not None:
            progress.log(f"  radial smoothing: band {bi + 1}/{nb}", None)
    for k in range(len(outs)):
        outs[k][w <= 0] = 0.0
    return outs


def build_pconv(wd, progress, lum_dn=None, disc=None, prom=None,
               cy=None, cx=None, frac=None, denoise="fine", nf=None, R=None):
    """The partial-convolution unsharp-mask set, written to pconv.npy / pconv_log.npy.

    Called with everything already in hand during a stack, and with nothing but
    a work directory afterwards -- so a folder stacked before 0.22.64 can gain
    the layer without re-stacking. The rebuild path re-reads hdr_lum.npy and
    redoes the denoise, which is seconds; the polar blur is the whole cost.

    Built on the LOG-MAPPED image, not on log10 luminance: the published masks are
    differences of im_log and it is im_log they are added back to, so any other
    base would be a different filter wearing the same name.

    Stored as float16. These are high-pass residuals of a 0..1 image with an
    amplitude of about a thousandth, so float16 carries them to four figures and
    the set costs 2 bytes a pixel a scale instead of 4.

    Returns the stats dict, or None if it could not be built.
    """
    try:
        geo = json.load(open(os.path.join(wd, "geometry.json")))
        if cy is None or cx is None:
            cy, cx = geo["cy"], geo["cx"]
        R = geo["R"]
        # ECLIPSEFORGE_PCONV_NODENOISE=1: build the masks on the RAW merged
        # luminance instead of the denoised master.
        #
        # WHY THIS IS A QUESTION AT ALL. The recipe builds its masks on the log-mapped
        # HDR straight out of the merge. We build them on `lum_dn`, which the
        # "fine" profile has already soft-thresholded at 1.0-1.5 sigma in its two
        # finest Gaussian bands -- and then the renderer's Noise threshold slider
        # soft-thresholds the 2 px MASK again. Two soft thresholds in series on
        # the same spatial band do not add up to a stronger one: the first
        # removes the coefficients, the second removes what is left above them,
        # and what survives is sparse and isolated. That is the speckled look,
        # and it is why raising the slider takes structure with it.
        #
        # Not made the default, because "fine" denoise is also what keeps the
        # far field from tearing itself apart, and which way is better is a
        # picture judgement on a real bracket, not a number. One run each.
        # RAW IS THE DEFAULT SINCE 0.23.7 (build 10). Measured on the reference
        # set beyond 3 R: the merged luminance has clean Gaussian noise (0.30%
        # of pixels above 3 sigma, the textbook 0.27%), but the 2 px mask built
        # on the DENOISED master had 2.0% above 3 sigma and 0.45% above 5 sigma
        # -- 35,000 isolated single pixels of both signs in one far-field crop.
        # Those are the band denoise's sparse survivors: stronger than any
        # structure, so no threshold can take them without taking the corona.
        # On the raw merge the sigma model is right and the threshold does what
        # it says. ECLIPSEFORGE_PCONV_DENOISED=1 restores the old base for an A/B.
        _raw_base = (os.environ.get("ECLIPSEFORGE_PCONV_DENOISED") != "1"
                     or os.environ.get("ECLIPSEFORGE_PCONV_NODENOISE") == "1")
        if _raw_base:
            lum_dn = None       # force the reload below, ignoring what we were
            progress.log("  partial convolution: input is the raw merged "
                         "luminance", None)
        if lum_dn is None:
            lum = np.load(merge_lum_path(wd))
            ks = DENOISE_PROFILES.get(denoise, DENOISE_PROFILES["fine"])
            H, W = lum.shape
            yy = np.arange(H, dtype=np.float32)[:, None] - cy
            xx = np.arange(W, dtype=np.float32)[None, :] - cx
            rr = np.sqrt(yy * yy + xx * xx)
            if _raw_base:
                ks = (0.0, 0.0, 0.0, 0.0)
            if any(k > 0 for k in ks):
                progress.log("  partial convolution: re-deriving the denoised master", None)
                lum_dn = (10.0 ** denoise_loglum(
                    np.log10(np.clip(lum, 1.0, None)),
                    photon_floor(lum, rr), ks=ks)).astype(np.float32)
            else:
                lum_dn = lum
            del lum
        else:
            H, W = lum_dn.shape
            yy = np.arange(H, dtype=np.float32)[:, None] - cy
            xx = np.arange(W, dtype=np.float32)[None, :] - cx
            rr = np.sqrt(yy * yy + xx * xx)
        # THE MASKS' OWN DISC IS 5 PX WIDER THAN THE RENDER'S (0.23.6). The
        # disc mask sits mid-way down the limb ramp (margin 9 px against a
        # 20-80% transition of 8-10 px on the reference set), so the first few
        # pixels outside it are part Moon. Every mask reads them as a dark
        # line: measured, the 2 px mask's mean there was -2.4 to -3.6 times
        # the whole structure signal, and no fit can repair data that really
        # is dark. Excluding them from the fit AND from the mask costs nothing
        # the renderer shows -- the composite's own edge blend covers that
        # band -- and takes the line out.
        margin = float(geo.get("limb_margin",
                               geo.get("Rmask", R + 4.0) - R)) + PCONV_LIMB_PAD
        prof = geo.get("limb_prof")
        Rmap = (limb_radius_map(prof, (H, W), cy, cx, margin)
                if prof else np.float32(R + margin))
        disc = rr < Rmap
        if prom is None:
            prom = prominence_mask(wd, geo, (H, W), rr, R, progress=progress)
        progress.log(f"partial convolution: unsharp masks at "
                     f"{', '.join('%g' % s for s in PCONV_SCALES)} px...", frac)
        hk = np.float32(10.0 ** float(
            os.environ.get("ECLIPSEFORGE_PCONV_LOGK", "6")))
        # THE LOG BASE IS NORMALISED TO THE CORONA'S OWN MAXIMUM, NOT CLIPPED
        # (build 13). This was xn = clip(lum / percentile(lum, 99.95), 0, 1):
        # the brightest 0.05 % of the FRAME -- 22,000 px on a 44 Mpx set, a
        # band some 25 px wide along the limb where the inner corona is
        # brightest -- sat flat at 1.0, and so did every mask there (zero
        # structure in a clipped plateau). Measured on the reference set's
        # NW limb: pconv_log at exactly 1.000 from 1.03 to 1.07 R in that
        # sector, 0.989 and unclipped in the control sector; with Base
        # weight above 0 the plateau printed as a bright band with a hard
        # outer edge (the "sharp rim" seen in testing), and the masks had nothing to add
        # inside it. Now the top of the scale is the brightest corona
        # pixel outside the disc and the prominence patches (a high
        # percentile of that region, against a stray pixel), nothing above
        # it is clipped, and the base is renormalised so the corona still
        # spans 0..1. Prominences, which the masks exclude anyway, are the
        # only thing that can reach the clip at 1.
        _cor = ~disc
        if prom is not None:
            _cor &= ~prom
        _pk = (float(np.percentile(lum_dn[_cor], 99.999)) if _cor.any()
               else float(np.percentile(lum_dn, 99.95)))
        _pk = max(_pk, 1e-6)
        xn = np.clip(lum_dn / _pk, 0, None)
        imlog = (np.log1p(hk * xn) / np.log1p(hk)).astype(np.float32)
        _top = float(imlog[_cor].max()) if _cor.any() else 1.0
        if _top > 1.0:
            imlog /= np.float32(_top)
        imlog = np.clip(imlog, 0.0, 1.0, out=imlog)
        progress.log("  partial convolution: log base top "
                     f"{_pk:.4g}, {(_cor & (lum_dn > _pk)).sum()} "
                     "corona px above it (not clipped)", None)
        del _cor
        # THE EXPECTED NOISE OF im_log, PER PIXEL, so the renderer can tell a
        # mask coefficient that is structure from one that is noise.
        #
        # photon_floor gives the sigma of log10(luminance) from the photon
        # model. im_log is a different curve, so the sigma has to be carried
        # through it:  d(im_log)/d(log10 L) = ln(10) * xn * k / ((1 + k*xn) *
        # ln(1+k)).  That derivative is the whole reason the far field looks
        # grainy -- it is about 800x larger out there than at the limb at
        # k = 1e3 -- and it is exactly what makes the threshold scale correctly
        # with radius without anyone tuning a radius profile.
        # the MERGED floor (audit A7), not the single-exposure model: passed
        # in by build_layers, re-derived here on a standalone rebuild
        if nf is not None and nf.shape == lum_dn.shape:
            _sl = nf
        else:
            _Rh = R
            if _Rh is None:
                try:
                    _Rh = float(json.load(open(os.path.join(wd, "geometry.json")))["R"])
                except Exception:
                    _Rh = 0.0
            _sl, _ = merged_noise_floor(wd, lum_dn, rr, _Rh, progress=progress)
        _d = (np.log(10.0) * xn * hk
              / ((1.0 + hk * xn) * np.log1p(hk))).astype(np.float32)
        sig_log = (_sl * _d).astype(np.float32)
        del xn, _sl, _d
        w = (~disc).astype(np.float32)
        w_disc = w.copy()
        if prom is not None:
            w[prom] = 0.0
        # coverage relative to the disc-only weight: 1 wherever only the Moon
        # reduced it, < 1 around a prominence patch. The first-order fit takes
        # care of the Moon; the taper below is for the patches only.
        # The polar blur is the memory peak of the whole run: nothing it does
        # not need stays in memory across it (audit 2026-10-10). sig_log goes
        # to disk now and comes back memory-mapped; rr is recomputed.
        np.save(os.path.join(wd, "pconv_sigma.npy"), sig_log.astype(np.float32))
        _H, _W = imlog.shape
        del sig_log, rr, lum_dn
        blurs, covs = polar_partial_blur(imlog, w, cy, cx, PCONV_SCALES,
                                         progress=progress, w_ref=w_disc,
                                         order=2, frac_span=(_DF["pconv"], _DF["inner_bg"]))
        del w_disc, w
        sig_log = np.load(os.path.join(wd, "pconv_sigma.npy"), mmap_mode="r")
        rr = np.sqrt((np.arange(_H, dtype=np.float32)[:, None] - cy) ** 2
                     + (np.arange(_W, dtype=np.float32)[None, :] - cx) ** 2)
        good = ~disc if prom is None else (~disc & ~prom)
        Ms, bias, Mraw = [], [], []
        for b, cv in zip(blurs, covs):
            m = (imlog - b).astype(np.float32)
            bias.append(_mask_bias(m, rr, good, R))
            # With the first-order fit at the limb the collar this removed is
            # measured rather than assumed: the limb-bias numbers in the log
            # say what is left, and ECLIPSEFORGE_PCONV_NODERADIAL=1 skips it for
            # an A/B on the same workdir.
            if os.environ.get("ECLIPSEFORGE_PCONV_NODERADIAL") != "1":
                m = _deradial(m, rr, good)
            Mraw.append(m)
            del m
        del blurs
        _radial = float(os.environ.get("ECLIPSEFORGE_PCONV_RADIAL", PCONV_RADIAL))
        if _radial > 0:
            progress.log(f"  partial convolution: radial mask smoothing, "
                         f"sigma {_radial:g} x scale", None)
            Mraw = polar_radial_smooth(Mraw, good.astype(np.float32), cy, cx,
                                       [_radial * float(s_) for s_ in PCONV_SCALES],
                                       progress=progress)
        # The per-scale response of the polar high-pass to UNIT white noise,
        # measured on a probe rather than assumed, so the threshold is in real
        # sigma units. Same trick denoise_loglum uses for its band levels.
        # 1024 px, so the 32 px mask and its 64 px radial smoothing have room;
        # measured on the annulus 100-400 px from the probe's centre.
        _pr = np.random.default_rng(4242).standard_normal((1024, 1024)).astype(np.float32)
        _pw = np.ones_like(_pr)
        _pb, _ = polar_partial_blur(_pr, _pw, 512.0, 512.0, PCONV_SCALES, band=512,
                                    order=2)
        _pm = [(_pr - b).astype(np.float32) for b in _pb]
        del _pb
        if _radial > 0:
            _pm = polar_radial_smooth(_pm, _pw, 512.0, 512.0,
                                      [_radial * float(s_) for s_ in PCONV_SCALES])
        _py, _px = np.mgrid[0:1024, 0:1024]
        _pa = np.hypot(_py - 512.0, _px - 512.0)
        _pa = (_pa > 100) & (_pa < 400)
        resp = [float(np.std(m_[_pa])) for m_ in _pm]
        # ... and the long window's further gain on that, for the gate
        _gate_noise = list(resp)
        if float(os.environ.get("ECLIPSEFORGE_PCONV_GATE", PCONV_GATE)) > 0 and _radial > 0:
            _gl = float(os.environ.get("ECLIPSEFORGE_PCONV_GATE_LEN", PCONV_GATE_LEN))
            _pl = polar_radial_smooth(_pm, _pw, 512.0, 512.0,
                                      [_gl * float(s_) for s_ in PCONV_SCALES])
            _gate_noise = [float(np.std(m_[_pa])) for m_ in _pl]
            del _pl
        del _pr, _pw, _pm, _py, _px, _pa
        # The stats the renderer normalises against are taken BEFORE the gate:
        # `resp` is the noise response of blur + smoothing, and the threshold
        # slider must keep meaning "k sigma" after the gate has emptied the far
        # field. rms / rms_struct likewise, so the gain does not jump.
        _gate = float(os.environ.get("ECLIPSEFORGE_PCONV_GATE", PCONV_GATE))
        _glen = float(os.environ.get("ECLIPSEFORGE_PCONV_GATE_LEN", PCONV_GATE_LEN))
        _rms_pre = [float(np.std(m_[good])) for m_ in Mraw]
        if _gate > 0 and _radial > 0:
            progress.log(f"  partial convolution: long-window gate at {_gate:g} "
                         f"sigma, window {_glen:g} x scale", None)
        for _i, (m, cv) in enumerate(zip(Mraw, covs)):
            sg_ = PCONV_SCALES[_i]
            if _gate > 0 and _radial > 0:
                # one mask at a time: the long windows are 4x the pad of the
                # display smoothing and five at once would not fit
                _ml = polar_radial_smooth([m], good.astype(np.float32), cy, cx,
                                          [_glen * float(PCONV_SCALES[_i])])[0]
                _zl = np.abs(_ml) / np.maximum(
                    np.float32(_gate) * _gate_noise[_i] * sig_log, 1e-12)
                del _ml
                m = m * np.clip(_zl - 1.0, 0.0, 1.0).astype(np.float32)
                del _zl
            # THE RECIPE'S STEP 4: "replace any pixels restricted by the mask with
            # zero". Leaving it out is what put a row of dark blobs in an arc
            # below the Moon on one test set.
            #
            # Where the mask is 0 the partial convolution has no data to work
            # with, so `blur` is whatever num/max(den, 1e-4) happens to produce
            # and the difference from it is meaningless. Measured on a fixture
            # with a prominence mask like the real one, |M| inside the masked
            # patches against |M| over the corona:
            #
            #     2 px  x174    4 px  x91    8 px  x14    16 px  x12    32 px  x9
            #
            # and those patches sit out to 1.35 R, well OUTSIDE the disc mask,
            # so they reach the picture. At 2 px the blobs are two orders of
            # magnitude above the structure the layer is supposed to carry.
            #
            # The taper matters as much as the zeroing: a hard cut leaves the
            # RIM of every patch, where coverage is low but not zero and the
            # division amplifies whatever little it saw. Fading from 0.35 to
            # 0.7 coverage takes the rim with it.
            # `cv` is coverage RELATIVE to the disc-only weight (see the call),
            # so this fades the rim of a prominence patch and leaves the limb
            # alone: the dead band the old taper drew around the Moon -- one
            # sigma wide per scale, nothing in it -- is gone.
            _t = np.clip((np.asarray(cv, np.float32) - 0.35) / 0.35, 0.0, 1.0)
            m *= (_t * _t)
            m[~good] = 0.0
            # THE PROMINENCE PATCHES ARE FILLED, NOT LEFT FLAT (build 12).
            # Zero inside the patch was the recipe's step 4, and it is right for
            # the data: the mask there is the prominence against a blur that
            # never saw it, 10-170x the corona signal. But a zeroed patch is
            # a flat cut-out with the dilated mask's blobby outline, and it
            # showed. Inside the patch (and only there -- the disc stays
            # zero) the mask is now the partial Gaussian continuation of its
            # own surroundings, sigma 2x the scale with an 8 px floor: no
            # real detail, there is none the mask can carry, but no edge.
            if prom is not None:
                _pp = prom & ~disc
                if _pp.any():
                    _sg = max(8.0, 2.0 * float(sg_))
                    _g = good.astype(np.float32)
                    _num = _pgauss(m * _g, _sg)
                    _den = _pgauss(_g, _sg)
                    m[_pp] = (_num[_pp] / np.maximum(_den[_pp], 1e-3)).astype(np.float32)
                    del _num, _den, _g
                del _pp
            Ms.append(m.astype(np.float16))
            del _t, m
        M = np.stack(Ms)
        del covs, Ms, Mraw
        bias2 = [_mask_bias(np.asarray(M[i], np.float32), rr, good, R)
                 for i in range(len(PCONV_SCALES))]
        np.save(os.path.join(wd, "pconv.npy"), M)
        np.save(os.path.join(wd, "pconv_log.npy"), imlog.astype(np.float32))
        # pconv_sigma.npy was written before the polar blur (memory), see above
        _rms = _rms_pre
        # THE STRUCTURE PART OF EACH MASK'S SPREAD, separated from the noise
        # part, because the renderer divides the Amplification slider by it.
        #
        # `_rms` is the mask's total spread over the corona, and on a short or
        # noisy bracket most of that IS noise -- the 2 px mask especially, which
        # is the one the slider is normalised to. Dividing the gain by a number
        # made of noise means "Amplification 0.1" buys ten percent of the
        # display range PER SIGMA OF NOISE, and the same slider setting delivers
        # a quiet picture on a clean set and a grainy one on a noisy set. That
        # is backwards: the control should hold the amount of STRUCTURE steady.
        #
        # Both terms are already measured. `resp[i]` is this scale's response to
        # unit white noise through the same polar high-pass, and `sig_log` is the
        # per-pixel sigma of im_log from the photon model, so the noise the mask
        # is expected to carry is resp[i] * rms(sig_log), and
        #
        #     structure^2 = total^2 - noise^2
        #
        # with a floor at 25% of the total so a mask that measures as pure noise
        # cannot drive the gain to infinity. Old workdirs have no such figure and
        # the renderer falls back to `rms`, unchanged.
        _sg = float(np.sqrt(np.mean(np.square(
            np.asarray(sig_log, np.float32)[good]))))
        _rms_s = []
        for i, _t in enumerate(_rms):
            _nz = float(resp[i]) * _sg if i < len(resp) else 0.0
            _rms_s.append(float(max((_t * _t - _nz * _nz) ** 0.5
                                    if _t > _nz else 0.0, 0.25 * _t)))
        st = {"scales": [float(s) for s in PCONV_SCALES],
              "logK": float(np.log10(float(hk))),
              "build": PCONV_BUILD,
              "resp": resp,
              "base": "raw" if _raw_base else "denoised",
              "radial": _radial,
              "gate": _gate if _radial > 0 else 0.0, "gate_len": _glen,
              "sigma_rms": _sg,
              "limb_bias_before": bias, "limb_bias_after": bias2,
              "rms": _rms, "rms_struct": _rms_s}
        progress.log("  partial convolution: mask rms over the corona "
                     + ", ".join("%g px %.2e" % (s, v)
                                 for s, v in zip(PCONV_SCALES, st["rms"])), None)
        # 0.23.9: the "of which structure" line printed 25% on every scale --
        # that is the floor below, not a measurement: between 1.5 and 4 R the
        # masks' total spread is 13-24% BELOW what the photon model predicts
        # for noise alone, so total^2 - noise^2 is negative there. The
        # Amplification slider now takes its scale from the coarsest mask just
        # outside the limb (render.Layers.pconv_ref), which is structure on the
        # reference stack (99%), measured here the same way for the log.
        _top = np.asarray(M[-1, ::4, ::4], np.float32)
        _rq = rr[::4, ::4]
        _sh = ((_rq > float(geo.get("Rmask", R + 4.0))) & (_rq < 1.5 * R)
               & (_top != 0))
        _ref = float(np.std(_top[_sh])) if _sh.sum() > 1000 else 0.0
        st["amp_ref"] = _ref
        progress.log("  partial convolution: amplification scale %.2e "
                     "(%g px mask, limb to 1.5 R)"
                     % (_ref, PCONV_SCALES[-1]), None)
        del _top, _rq, _sh
        progress.log(
            "  partial convolution: limb bias at 1.05-1.3 R (mask mean / structure) "
            + ", ".join("%g px %+.2f->%+.2f" % (s, a, b)
                        for s, a, b in zip(PCONV_SCALES, bias, bias2)), None)
        del M, imlog, sig_log
        return st
    except Exception as e:
        progress.log(f"[warn] partial convolution: masks not built ({e})", None)
        for f in ("pconv.npy", "pconv_log.npy", "pconv_sigma.npy"):
            p = os.path.join(wd, f)
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        return None


def _prom_feather(pm, k):
    """Weight 0..1 for blending MGN to its flat 0.5 inside the prominence holes:
    1 on the hole itself, fading to 0 over ~2-3k px OUTSIDE it.

    WHY. mgn() sets masked pixels to 0.5 with the boolean mask, so the hole has
    a hard edge, and prominence_mask's 8 px dilation makes it a hard-edged
    notch bitten into the limb -- a flat pale patch beside every prominence
    whose boundary prints as a line in the composite. On the reference set, MGN
    contrast 0 made it vanish, nothing else did. The interior stays exactly
    0.5: an MGN value computed with the pixel's own brightness excluded from
    its mean is undefined (see the note above prominence_mask's call), so the
    fade lives outside the hole, never inside it. ECLIPSEFORGE_PROM_FEATHER
    overrides the width for A/B runs; 0 restores the hard edge."""
    k = float(os.environ.get("ECLIPSEFORGE_PROM_FEATHER", k))
    m = np.asarray(pm, bool)
    if k <= 0:
        return m.astype(np.float32)
    f = _pgauss(
        ndimage.binary_dilation(m, iterations=int(round(k))).astype(np.float32), k)
    return np.maximum(f, m.astype(np.float32))


def merged_noise_floor(wd, lum, r, R, nf=None, progress=None, lstats=None):
    """The noise floor of the merge: the single-exposure photon model raised
    to the merge's own propagated noise (merge_noise.npy) wherever that is
    larger -- near the limb, where the short tiers carry the merge, by 3-4x.
    Sigma of log10(luminance), as photon_floor returns it. One function for
    build_layers and build_pconv (audit 2026-10-10, A7: pconv_sigma used the
    single-exposure model alone, so the Noise threshold passed ~3.5x more
    noise just outside the limb than at 1.3 R)."""
    if nf is None:
        nf = photon_floor(lum, r)
    _mnp = os.path.join(wd, "merge_noise.npy")
    if not os.path.exists(_mnp) or os.environ.get("ECLIPSEFORGE_NO_MERGENOISE", "") not in ("", "0"):
        return nf, None
    try:
        _mn = np.load(_mnp).astype(np.float32)
        if _mn.shape != nf.shape:
            return nf, None
        _mn = _pgauss(_mn, 4.0) / np.log(10.0)    # relative -> sigma of log10
        _rmax = r.max()
        _sky = (r > 0.75 * _rmax) & (r < 0.95 * _rmax) & (_mn > 0)
        if _sky.sum() <= 1000:
            return nf, None
        _k = float(np.median(nf[_sky]) / max(np.median(_mn[_sky]), 1e-12))
        _mn *= np.float32(_k)
        _lr = (r > R) & (r < 1.05 * R)
        _before = float(np.median(nf[_lr])) if _lr.any() else 0.0
        nf = np.maximum(nf, _mn).astype(np.float32)
        _after = float(np.median(nf[_lr])) if _lr.any() else 0.0
        info = {"scale": _k, "floor_1.0_1.05R_before": _before,
                "floor_1.0_1.05R_after": _after}
        if lstats is not None:
            lstats["merge_noise"] = info
        if progress is not None:
            progress.log(f"noise floor: {_after / max(_before, 1e-12):.1f}x "
                         f"the single-exposure model at 1.00-1.05 R", None)
        del _mn
        return nf, info
    except Exception as _e:
        if progress is not None:
            progress.log(f"[warn] merge noise map not used ({_e})", None)
        return nf, None


def merge_lum_path(wd):
    """The luminance the detail layers are built on: the corona without its
    prominence light when the 0.24 layer is on and was made, else the merge."""
    from .promlayer import layer_mode, CORONA_LUM
    p = os.path.join(wd, CORONA_LUM)
    if layer_mode() and os.path.exists(p):
        return p
    return os.path.join(wd, "hdr_lum.npy")


def build_inner_corona(wd, progress, denoise="off"):
    """inner.npy / inner0.npy: the two multiscale passes on the short-exposure
    stack (short_lum.npy), about the inner stack's own disc. Split out of
    build_layers (audit 2026-10-10) so it can be rebuilt and tested alone;
    returns the stats build_layers used to collect."""
    lstats = {}
    ks = DENOISE_PROFILES.get(denoise, DENOISE_PROFILES["fine"])
    do_dn = any(k > 0 for k in ks)
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = geo["cy"], geo["cx"], geo["R"]
    margin = float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))
    prof = geo.get("limb_prof")
    H, W = np.load(os.path.join(wd, "short_lum.npy"), mmap_mode="r").shape
    progress.log("inner corona layers...", _DF["inner_bg"])
    shortL = np.load(os.path.join(wd, "short_lum.npy"))

    # --- this layer gets its OWN lunar geometry ---
    # The inner stack is built from the four SHORTEST tiers, which were shot in
    # the first seconds of the bracket; the merged image spans the whole of it.
    # The Moon is therefore in a different place in the two, by ~20 px on the
    # reference set -- the pipeline already measures exactly this offset for the
    # prominence tier and reports it. Masking this layer with the MERGED disc
    # puts the mask off-centre, and an off-centre disc mask prints as a bright
    # arc on one side of the limb and a dark arc on the other. That pair of arcs
    # was the ring in the composite.
    #
    # Each layer is masked by the disc IT sees. The composite then masks by the
    # merged disc as well, so the two exclusions union naturally and no layer
    # contributes light from where its own Moon was.
    cys, cxs, Rs = cy, cx, R
    try:
        _ig = geo.get("inner_geom")
        if _ig:
            cys, cxs, Rs = float(_ig["cy"]), float(_ig["cx"]), float(_ig["R"])
            lstats["inner_geom"] = {"cy": cys, "cx": cxs, "R": Rs,
                                    "offset_px": float(np.hypot(cys - cy, cxs - cx))}
            progress.log(f"inner-stack lunar disc (track): "
                         f"({cys:.0f},{cxs:.0f}) R={Rs:.0f}px, "
                         f"{np.hypot(cys - cy, cxs - cx):.0f}px from merged limb",
                         None)
    except Exception as e:
        progress.log(f"[warn] inner-stack geometry unavailable ({e}), merged used", None)
    _yi = np.arange(H, dtype=np.float32)[:, None] - cys
    _xi = np.arange(W, dtype=np.float32)[None, :] - cxs
    r_s = np.sqrt(_yi * _yi + _xi * _xi)
    # the same oval about the short stack's own centre (audit A5): the mask
    # used to be a circle at Rs + margin, 0.5 px from the limb on one axis
    # and 11 px on the other
    if prof and abs(Rs - R) < 0.05 * R:
        _prof_s = np.asarray(prof, np.float32) + np.float32(Rs - R)
        valid_s = r_s > limb_radius_map(_prof_s, (H, W), cys, cxs, margin)
        r_s_rel, _dr_s = limb_rel(r_s, cys, cxs, _prof_s, Rs)
    else:
        valid_s = r_s > (Rs + margin)
        r_s_rel, _dr_s = r_s, None
    inner_field_s = valid_s & (r_s < 4 * Rs)

    nfs = photon_floor(shortL, r_s)
    Ls = np.log10(np.clip(shortL, 1.0, None))
    ann = (r_s_rel > Rs + 2) & (r_s < 1.5 * Rs)
    Lsf = (Ls - fourier_background(Ls, r_s_rel, cys, cxs, int(Rs) + 3,
                                   dr=_dr_s, R_ref=Rs)).astype(np.float32)
    shalf = max(6.0 * float(np.std(Lsf[inner_field_s])), 1e-3) \
        if inner_field_s.any() else 0.05
    # same rule, one octave coarser -- 0.1286 * 622 = 80 px on the reference set
    _scs = scale_ladder(0.1286 * Rs * 2.0, max(resolution_floor(Lsf, r_s, Rs), 2.5))
    # BOXED (audit 2026-10-10, C1). The render mixes this layer in only
    # inside 1.45 R (wI closes there), yet both multiscale passes ran over
    # the whole frame with a 159 px top scale -- the longest step of the
    # build after the polar blur. The box reaches 1.45 R plus 3.2 x the top
    # scale, so inside 1.45 R nothing sees the box edge; the flatten, the
    # normalisation span (`shalf`, from the whole frame) and the ladder are
    # computed above, on the full frame, exactly as before. Outside the box
    # the layer is 0.5, its neutral value. 5-6x less work and memory.
    _bh = int(np.ceil(1.45 * Rs + 3.2 * max(_scs)))
    _by0, _by1 = max(0, int(cys) - _bh), min(H, int(cys) + _bh)
    _bx0, _bx1 = max(0, int(cxs) - _bh), min(W, int(cxs) + _bh)
    _bx = (slice(_by0, _by1), slice(_bx0, _bx1))
    _full = (_by1 - _by0, _bx1 - _bx0) == (H, W)
    if not _full:
        progress.log(f"  inner corona: computed in a {_bx1 - _bx0}x{_by1 - _by0} px box "
                     f"(the layer is used inside 1.45 R)", None)
    Lsf_b = np.ascontiguousarray(Lsf[_bx]); valid_b = np.ascontiguousarray(valid_s[_bx])
    r_s_rel_b = np.ascontiguousarray(r_s_rel[_bx]); ann_b = np.ascontiguousarray(ann[_bx])
    nfs_b = np.ascontiguousarray(nfs[_bx])
    cys_b, cxs_b = cys - _by0, cxs - _bx0
    del Lsf, nfs
    common = dict(scales=_scs, k=0.8, global_wt=0.0,
                  valid=valid_b, norm_span=(-shalf, shalf))

    def _embed(a):
        if _full:
            return a.astype(np.float32)
        out = np.full((H, W), 0.5, np.float32)
        out[_bx] = a
        return out
    # Two multiscale passes follow, and together they are among the longest
    # steps of the build. Announce each one: without these the progress bar
    # and the log both stand still for the majority of the detail stage.
    progress.log(f"  inner corona: raw pass, scales "
                 f"{', '.join('%.1f' % x for x in _scs)} px", _DF["inner_raw"])
    raw = _deband(mgn(Lsf_b, floor_map=None, gains=(1, 1, 1, 1, 1, 1), **common),
              r_s_rel_b, valid_b, cys_b, cxs_b, Rs + margin, dr=_dr_s, R_ref=Rs)
    np.save(os.path.join(wd, "inner0.npy"), _embed(_soft_norm(raw, ann_b)))
    if do_dn:
        progress.log("  inner corona: denoising the short stack", _DF["inner_dn"])
    Ls_dn = denoise_loglum(Lsf_b, nfs_b, ks=tuple(k * 0.85 for k in ks)) if do_dn else Lsf_b
    progress.log("  inner corona: denoised pass", _DF["inner_cln"])
    clean = _deband(mgn(Ls_dn, floor_map=nfs_b, gains=(0.8, 0.95, 1, 1, 1, 1), **common),
                r_s_rel_b, valid_b, cys_b, cxs_b, Rs + margin, dr=_dr_s, R_ref=Rs)
    clean = _soft_norm(clean, ann_b)
    np.save(os.path.join(wd, "inner.npy"), _embed(clean))
    del nfs_b, raw, Ls_dn, Lsf_b, valid_b, r_s_rel_b, ann_b
    return lstats


def build_layers(wd, progress, denoise="off", earthshine=False,
                 fnrgf_preset="ours", partialconv=True):
    if denoise is True:
        denoise = "fine"
    if denoise is False:
        denoise = "off"
    lstats = {}
    ks = DENOISE_PROFILES.get(denoise, DENOISE_PROFILES["fine"])
    do_dn = any(k > 0 for k in ks)
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    cy, cx, R = geo["cy"], geo["cx"], geo["R"]
    margin = float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))
    prof = geo.get("limb_prof")
    # THE 0.24 PROMINENCE LAYER (promlayer.py, top of the 0.24 section): every
    # layer below is built on the merge with its H-alpha light taken out by
    # colour, and the prominences come back as their own layer.
    from . import promlayer as _plm
    for _f in (_plm.CORONA_RGB, _plm.CORONA_LUM):
        _fp = os.path.join(wd, _f)
        if os.path.exists(_fp):
            try:
                os.remove(_fp)
            except OSError:
                pass
    if _plm.layer_mode():
        try:
            progress.log("prominence layer: corona without prominences...", None)
            lstats["prom_corona"] = _plm.clean_corona(wd, geo, progress)
            lstats["prom_light"] = _plm.build_light(wd, geo, progress)
        except Exception as _e:
            progress.log(f"[warn] prominence layer not built ({_e}); prominences stay in "
                         f"the corona", None)
            for _f in (_plm.CORONA_RGB, _plm.CORONA_LUM):
                try:
                    os.remove(os.path.join(wd, _f))
                except OSError:
                    pass
    # THE STAR LAYER (stars.py, 0.25.1): the stars found in the merge are
    # lifted out of the same corona, so no detail filter sharpens them into
    # rings; the render lays them back over the finished picture.
    if _plm.layer_mode() and os.path.exists(os.path.join(wd, _plm.CORONA_LUM)):
        try:
            from . import stars as _stm
            lstats.update(_stm.remove(wd, progress))
        except Exception as _e:
            progress.log(f"[warn] star layer not built ({_e}); stars stay in the corona", None)
    lum = np.load(merge_lum_path(wd))
    H, W = lum.shape
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx)
    disc = r < R - 6
    # per-azimuth mask radius (falls back to a circle for old caches)
    if prof:
        Rmap = limb_radius_map(prof, (H, W), cy, cx, margin)
    else:
        Rmap = np.float32(R + margin)
    disc_m = r < Rmap
    # limb-relative radius for every ring statistic (audit A5, see limb_rel)
    r_rel, _dr = limb_rel(r, cy, cx, prof, R)
    if _dr is not None:
        lstats["limb_rel"] = {"oval_px": round(float(np.abs(_dr).max()), 2)}
        progress.log(f"ring statistics follow the limb (oval +-{np.abs(_dr).max():.1f} px), "
                     f"a circle beyond {LIMB_REL_FADE[1]:g} R", None)

    # THE MERGE'S OWN NOISE (TODO 1e, 0.24): where the propagated noise of
    # the merge is larger than C/sqrt(L) -- near the limb, where the short tiers
    # carry the merge -- it is the floor. See merged_noise_floor.
    nf, _ = merged_noise_floor(wd, lum, r, R, progress=progress, lstats=lstats)
    L = np.log10(np.clip(lum, 1.0, None))
    if do_dn:
        progress.log(f"denoising HDR master (multiscale, profile: {denoise})...", _DF["denoise"])
        Ldn = denoise_loglum(L, nf, ks=ks)
        lum_dn = (10.0 ** Ldn).astype(np.float32)
    else:
        Ldn = L
        lum_dn = lum

    # ALONG-FILAMENT SMOOTHING (2026-10-07). Coronal filaments run radially, so
    # along the radius they change slowly while photon noise does not; across
    # them (tangentially) both change. A Gaussian along the radius only, in
    # polar coordinates, removes noise without touching the filaments. Measured
    # on one test set at R 151: filament/noise (tangential over radial
    # band-pass, 1.3-2 R) 1.40 -> 1.76 at 1.5 px with sigma = 0.01 R. Every
    # detail layer below is built on this; the brightness base is not.
    _al = _envf("ECLIPSEFORGE_ALONG", ALONG_SIGMA_R)
    if _al > 0:
        progress.log(f"along-filament smoothing (sigma {_al * R:.1f} px along the radius, "
                     f"gated by coherence)...", None)
        _aw = np.clip((r / R - 1.02) / 0.06, 0.0, 1.0).astype(np.float32)
        _aw[disc_m] = 0.0
        # THE GATE (2026-10-07, from testing: "the background has this weird elongated
        # grain"): a plain radial blur turns leftover grain into radial streaks
        # wherever there is no filament to follow. So the smoothing is scaled
        # by how filament-like the neighbourhood is -- the structure-tensor
        # coherence in the radial/tangential frame, computed in CARTESIAN
        # pixels (a polar grid fakes a radial anisotropy at large radius) on the
        # background-removed log merge at half size. 0 in the gaps and the far
        # field, up to 1 on a clean filament. Between, the blur is partial.
        _gt = along_gate(Ldn, r, cy, cx, R)
        _as = polar_radial_smooth([np.asarray(Ldn, np.float32)], _aw, cy, cx, [_al * R])[0]
        _aw *= _gt
        Ldn = (Ldn + _aw * (_as - Ldn)).astype(np.float32)
        _gs = {"gate_median_1.3_2R": float(np.median(_gt[(r > 1.3 * R) & (r < 2.0 * R)])),
               "gate_median_2_3R": float(np.median(_gt[(r > 2.0 * R) & (r < 3.0 * R)]))}
        del _as, _aw, _gt
        lum_dn = (10.0 ** Ldn).astype(np.float32)
        lstats["along_filament"] = dict({"sigma_px": round(_al * R, 2), "sigma_R": _al}, **_gs)
        progress.log(f"  along-filament gate: median {_gs['gate_median_1.3_2R']:.2f} at 1.3-2 R, "
                     f"{_gs['gate_median_2_3R']:.2f} at 2-3 R", None)

    progress.log("MGN detail extraction...", _DF["mgn"])
    # 1) mask the disc out of the statistics entirely (normalized convolution)
    # 2) subtract the azimuthal radial profile first, so the real brightness
    #    peak at the limb is not re-sharpened into a hard ring
    # 3) normalise the flattened residual on the SAME span as the raw log
    #    luminance, so contrast (and the mgnContrast slider) behaves as before
    valid = r > Rmap
    Lf = (Ldn - fourier_background(Ldn, r_rel, cy, cx, int(R) + 3,
                                   dr=_dr, R_ref=R)).astype(np.float32)
    # THE LIMB RESIDUAL (build 29). The ring profile above starts at R+3 and
    # is smoothed over 6 rings, so it cannot follow the steep rise of the
    # corona's brightness in the first pixels outside the mask: the flattened
    # residual kept +0.04..+0.05 dex there (one test set: +0.054 at 1 px,
    # +0.028 at 6 px, +0.008 at 12 px; its spread is 0.07). Every MGN scale
    # then printed it as a bright ring 1-4 px out and a dark ring 5-12 px out.
    # Removed here as what it is -- the azimuthal median per 1 px of distance
    # from the limb mask, a pure radial term (nothing that varies around the
    # limb is touched, no smoothing), faded out between MGN_LIMB_M0 px.
    if MGN_LIMB_M0:
        _a0, _a1 = MGN_LIMB_M0
        _dl = r - Rmap
        _kl = valid & (_dl < _a1)
        if _kl.any():
            # half-pixel bins, interpolated between their centres: whole-pixel
            # steps left a 1 px concentric ripple of about +-0.04 in the fine
            # MGN layer (half-pixel: within the layer's noise, one test set)
            _bw = 0.5
            _nb = int(_a1 / _bw) + 1
            _ib = np.clip((_dl[_kl] / _bw).astype(np.int32), 0, _nb - 1)
            _vl = Lf[_kl]
            _med = np.zeros(_nb, np.float32)
            for _i in range(_nb):
                _s = _vl[_ib == _i]
                _med[_i] = float(np.median(_s)) if _s.size > 50 else 0.0
            _wl = np.clip((_a1 - _dl[_kl]) / (_a1 - _a0), 0.0, 1.0).astype(np.float32)
            Lf[_kl] -= _wl * np.interp(_dl[_kl], (np.arange(_nb) + 0.5) * _bw,
                                       _med).astype(np.float32)
            lstats["mgn_limb_residual_dex"] = [round(float(x), 4) for x in _med[:32:2]]
            progress.log("  MGN: limb residual removed (ring median %+.3f dex at 1 px, "
                         "%+.3f at 6 px, faded out by %g px)"
                         % (_med[int(1 / _bw)], _med[int(6 / _bw)], _a1), None)
            del _dl, _kl, _ib, _vl, _wl
    inner_field = valid & (r < 4 * R)
    sd = float(np.std(Lf[inner_field])) if inner_field.any() else 0.05
    half = max(6.0 * sd, 1e-3)          # gain matched to the residual's own scale
    # NOTHING CLIPPED AT THE ENDS OF THE SPAN (build 30, 2026-10-16). mgn()
    # maps the residual onto 0..1 over (-half, half) with a hard clip, and a
    # clipped pixel has no local contrast left: every scale term is 0 and the
    # layer is a flat 0.45 there. On the reference set (run of 2026-10-16) a
    # dark gap between streamers at 1.12-1.27 R, 8 o'clock, went to -0.278 dex
    # against a span of +-0.272 (6 sd): 4137 px flat in MGN and the fine MGN.
    # The span now also covers the 99.995th percentile of |residual| with 10 %
    # to spare (x1.14 there). The scale terms are ratios and do not change;
    # the global term's contrast drops by that factor (rms change 0.003 of the
    # layer away from the hole).
    if inner_field.any():
        _pe = float(np.percentile(np.abs(Lf[inner_field]), 99.995))
        if 1.1 * _pe > half:
            progress.log(f"  MGN span widened from +-{half:.3f} to +-{1.1 * _pe:.3f} dex "
                         f"(the darkest/brightest residual would have been clipped flat)", None)
            lstats["mgn_span_widened"] = [round(half, 4), round(1.1 * _pe, 4)]
            half = 1.1 * _pe
    # The ladder: top tied to R so it covers the same coronal structure at any
    # focal length (0.0643 * 622 = 40 px reproduces the reference set exactly),
    # bottom raised to whatever this image actually resolves.
    _fl = resolution_floor(Lf, r, R)
    _sc = scale_ladder(0.0643 * R, _fl)
    lstats["mgn_scales"] = {"px": [round(x, 2) for x in _sc],
                            "resolution_floor_px": round(_fl, 2)}
    progress.log(f"MGN scales {', '.join('%.1f' % x for x in _sc)} px "
                 f"(resolution floor {_fl:.1f} px)", None)
    # The partial-convolution mask: the disc, and the prominences too. See
    # prominence_mask -- +27% and +25% of near-limb coronal structure on the
    # rays that have a prominence, nothing measurable on the rays that do not.
    #
    # SCOPED DELIBERATELY. `valid` stays the disc-only mask, because every later
    # user of it -- the deband trend, the inner layers -- was measured
    # against that mask and none of them was measured against this one. Only
    # MGN's own statistics get the tighter mask.
    #
    # Consequence worth stating: a masked pixel's normalized value is undefined
    # (its own brightness is excluded from the mean it would be compared to), so
    # the prominence cores come out flat 0.5 in THIS layer -- the recipe's step 4,
    # "replace any pixels restricted by the mask with 0". Prominence structure
    # is carried by the promdet layer and the prominence gate, which exist for
    # exactly that, so nothing is lost; but it does mean the MGN layer viewed on
    # its own now has holes where the prominences are.
    _pm = prominence_mask(wd, geo, (H, W), r, R, progress=progress)
    valid_stat = valid if _pm is None else (valid & ~_pm)
    # PIXELS NO TIER COULD HOLD (TODO 0-b, 0.24): filled from the shortest
    # tier as a lower bound, not a measurement -- left out of the statistics
    # (3 px margin). Measured on one test crop: half the ring power.
    _nwp = os.path.join(wd, "nowt_mask.npy")
    if os.path.exists(_nwp) and os.environ.get("ECLIPSEFORGE_NO_MERGENOISE", "") in ("", "0"):
        try:
            _nw = np.load(_nwp)
            if _nw.shape == valid_stat.shape and _nw.any():
                _nw = ndimage.binary_dilation(_nw, iterations=3)
                valid_stat = valid_stat & ~_nw
                lstats["nowt_masked_px"] = int(_nw.sum())
                progress.log(f"  {int(_nw.sum()) / 1e3:.1f}k px held by no tier, excluded "
                             f"from statistics", None)
            del _nw
        except Exception as _e:
            progress.log(f"[warn] no-weight mask not used ({_e})", None)
    if _pm is not None:
        progress.log(f"  prominences masked out of the convolution "
                     f"({_pm.sum() / 1e3:.0f}k px)", None)
        lstats["prom_masked_px"] = int(_pm.sum())
    # 0.23.9: band-limited coarse terms and radius-faded fine scales -- see
    # the NOISE block at the top of this file. Both overridable for A/B runs.
    _bl = _envf("ECLIPSEFORGE_MGN_BL", MGN_BANDLIMIT)
    _bl_min = MGN_BANDLIMIT_MIN_R * R
    _fade_mode = os.environ.get("ECLIPSEFORGE_MGN_FADE", "1" if MGN_FADE else "0")
    _do_fade = _fade_mode != "0"
    # WHERE THIS STACK HAS STRUCTURE, per scale -- measured, and what the fade
    # follows. Logged as a table because it is the one line in the run that
    # says what the data resolves, whatever the filters then do with it.
    # Recipe 4: only when the fade is switched on -- the table decides nothing
    # otherwise, and read on its own it said "fine bands carry nothing" of a
    # stack whose outer corona lives at scales it never looked at.
    _ext, _stab, _rings = None, {}, []
    if _do_fade:
        _ext, _stab = structure_extent(Lf, r, R, cy, cx, valid)
        _rings = sorted(_stab)
        progress.log("  coronal structure by scale (radial/tangential power, "
                     "1 = noise, >= %.1f = structure):" % STRUCT_MIN, None)
        progress.log("    r/R   " + "  ".join("%2d-%2dpx" % b for b in STRUCT_BANDS), None)
        for rr in _rings:
            progress.log("    %4.2f  " % rr + "  ".join("%7.2f" % v for v in _stab[rr]), None)
        _ext_txt = ", ".join(
            "%d-%d px %s" % (a, b, "to the edge" if e is None else
                             ("nowhere" if e <= 0 else "to %.1f R" % e))
            for (a, b), e in zip(STRUCT_BANDS, _ext))
        progress.log("    structure extends: " + _ext_txt, None)
    if _do_fade and _fade_mode != "fixed":
        _fade = [mgn_fade_map(s, r, R, extents=_ext) for s in _sc]
    elif _do_fade:
        _fade = [mgn_fade_map(s, r, R) for s in _sc]
    else:
        _fade = None
    _ob = _envf("ECLIPSEFORGE_OUTER_BLUR", OUTER_BLUR_R)
    _fvn = _envf("ECLIPSEFORGE_FNRGF_VN", FNRGF_NOISE_FRAC)
    _nin = os.environ.get("ECLIPSEFORGE_NAFE_INPUT", NAFE_INPUT).strip().lower()
    _nin = "lf" if _nin == "lf" else "flatten"
    # what the report prints under "detail layers:" -- one line per departure
    # from 0.23.8, or the plain statement that there is none
    _sum = []
    if _bl > 0:
        _sum.append("MGN coarse terms band-limited at %g x scale from %.1f px" % (_bl, _bl_min))
    if _do_fade:
        _sum.append("MGN fine scales faded with radius (%s)"
                    % ("measured" if _fade_mode != "fixed" else "reference-set table"))
    if _ob > 0:
        _sum.append("FNRGF/NAFE input and tangential residual blurred from 0 px at "
                    "%g R to %.1f px at %g R" % (OUTER_BLUR_RANGE[0], _ob * R, OUTER_BLUR_RANGE[1]))
    if abs(_fvn - 0.10) > 1e-9:
        _sum.append("FNRGF added noise sqrt(Vn) %.2fx the outer residual" % _fvn)
    if _nin == "lf" and NAFE_BUILD:
        _sum.append("NAFE on the Fourier-flattened log luminance, corona-scaled axis, "
                    "%d levels" % NAFE_K_LF)
    _sum = ((["0.24 prominence layer: layers built on the corona with the H-alpha light "
              "taken out by colour; prominences as their own layer"]
             if os.path.exists(os.path.join(wd, "corona_lum.npy")) else [])
            + ["0.23.8's MGN, FNRGF and NAFE; tangential blur disc-aware (the limb rim); "
             "prominence gate and mask also from the merge's red excess; "
             "MGN's prominence holes feathered"]
            + (["overrides: " + "; ".join(_sum)] if _sum else []))
    lstats["layer_recipe"] = {
        "build": LAYER_BUILD,
        "fast": dict(FAST_BUILDS),
        "summary": _sum,
        "structure": ({"bands_px": [list(b) for b in STRUCT_BANDS],
                       "extent_R": _ext,
                       "table": {("%.2f" % k): [round(v, 2) for v in _stab[k]] for k in _rings},
                       "min_ratio": STRUCT_MIN} if _ext is not None else None),
        "mgn_bandlimit": _bl, "mgn_bandlimit_min_px": round(_bl_min, 2),
        "mgn_fade": (("measured" if _fade_mode != "fixed" else "fixed") if _do_fade else False),
        "outer_blur_R": _ob, "outer_blur_px": round(_ob * R, 2),
        "outer_blur_range": list(OUTER_BLUR_RANGE),
        "fnrgf_noise_frac": _fvn,
        "nafe_levels": NAFE_K_LF if _nin == "lf" else NAFE_K,
        "nafe_input": _nin,
        "tangential": "partial (disc-aware) blur"
                      + (", residual outer-blurred" if _ob > 0 else "")}
    if _fade is not None:
        _ftxt = []
        for s_, fm in zip(_sc, _fade):
            if fm is None:
                _ftxt.append("%.1f px: always" % s_)
            else:
                # the map is linear in r: recover its two ends for the log
                _r1 = float(r[fm > 0.999].max() / R) if (fm > 0.999).any() else 0.0
                _r0 = float(r[(fm > 0.001) & (r > 0)].max() / R) if (fm > 0.001).any() else 0.0
                _ftxt.append("%.1f px: to %.1f R, off by %.1f R" % (s_, _r1, _r0))
        progress.log("  MGN: coarse terms band-limited at %g x scale from %.1f px; "
                     "scale fade (%s): %s" % (_bl, _bl_min,
                     "measured" if _fade_mode != "fixed" else "reference-set table",
                     "; ".join(_ftxt)), None)
    elif _bl > 0:
        progress.log(f"  MGN: coarse terms band-limited at {_bl:g} x scale from "
                     f"{_bl_min:.1f} px; no scale fade", None)
    mgl = mgn(Lf, floor_map=nf, valid=valid_stat, norm_span=(-half, half), scales=_sc,
              bandlimit=_bl, bandlimit_min=_bl_min, fade=_fade)
    mgl = _deband(mgl, r_rel, valid_stat, cy, cx, R + margin, dr=_dr, R_ref=R)
    if _pm is not None and PROM_FEATHER_PX > 0:
        _pf = _prom_feather(_pm, PROM_FEATHER_PX)
        mgl = (mgl * (1.0 - _pf) + 0.5 * _pf).astype(np.float32)
        lstats["prom_feather_px"] = float(os.environ.get("ECLIPSEFORGE_PROM_FEATHER", PROM_FEATHER_PX))
    np.save(os.path.join(wd, "mgn.npy"), mgl.astype(np.float32))
    del mgl

    # SECOND MGN OVER THE THREE FINE SCALES ONLY.
    #
    # The gains above are Morgan & Druckmuller's NOISE-NORMALISATION constants
    # (their Fig. 4) -- 0.907 at w=1.25 rising to 1.0 by w=5 -- which correct for
    # a small kernel measuring a smaller local sigma on pure noise. They are not
    # amplification factors, and their effect is that all six scales get equal
    # say, tilted very slightly toward the COARSE end.
    #
    # The published recipe combines its masks as E = 100A + 60B + 20C + 10D (A=2px..D=16px):
    # normalised, 1 : 0.6 : 0.2 : 0.1, the finest scale weighted TEN TIMES the
    # coarsest. That is the opposite emphasis, and side by side on the reference
    # bracket it is the difference between slabs and filaments -- the coarse
    # scales dominate the layer's range, so fine structure arrives already
    # compressed against the rails.
    #
    # amp*coh RATES THE PUBLISHED LADDER LOWER in every shell (0.0535 -> 0.0300 at the
    # limb) and it is still the better picture. The score rewards radially
    # coherent structure and the coarse scales carry plenty of it; "delicate" is
    # not a thing it measures. This is an emphasis choice, so it is a slider.
    #
    # Storing the fine group separately makes any ladder that is constant within
    # a group a RENDER-TIME blend, because the layer is a weighted mean of its
    # per-scale terms. Measured, the blend reaches the true ladder: fine/coarse
    # energy ratio 1.09 as shipped, 3.18 at detailScale 1, 3.32 for the real
    # published gains -- and the two are indistinguishable side by side.
    progress.log("MGN fine scales (detail balance)...",
                 _DF.get("mgn_fine", 99.0))
    _nf = len(_sc) // 2
    mgf = mgn(Lf, floor_map=nf, valid=valid_stat, norm_span=(-half, half),
              scales=_sc[:_nf], gains=(0.907, 0.976, 0.994)[:_nf],
              bandlimit=_bl, bandlimit_min=_bl_min,
              fade=(_fade[:_nf] if _fade is not None else None))
    mgf = _deband(mgf, r_rel, valid_stat, cy, cx, R + margin, dr=_dr, R_ref=R)
    if _pm is not None and PROM_FEATHER_PX > 0:
        mgf = (mgf * (1.0 - _pf) + 0.5 * _pf).astype(np.float32)
        del _pf
    np.save(os.path.join(wd, "mgn_fine.npy"), mgf.astype(np.float32))
    lstats["mgn_fine_scales"] = [round(x, 2) for x in _sc[:_nf]]
    del nf, L, mgf          # Lf stays: NAFE takes it too (0.23.9)

    progress.log("FNRGF detail extraction...", _DF["fnrgf"])
    # EVERY ARGUMENT HERE WAS A DEFAULT UNTIL 0.23.2, INCLUDING THREE THAT
    # IMPLEMENT PUBLISHED BEHAVIOUR WE DOCUMENTED AND NEVER RAN.
    #
    #   mask        the prominence. Thesis p.81 names a prominence as one of two
    #               causes of this filter's own ring artifact. We already build
    #               the mask for the partial convolution.
    #   impulse     the other named cause. An azimuthal median on the FIT
    #               samples; her own remedy is a median on the whole input,
    #               which would cost resolution we do not need to spend.
    #   noise_frac  eqs. 6.11-6.13. sqrt(Vn) at 10-15% of the measured outer
    #               noise, ADDED to the local variance. The alternative our
    #               `else` branch takes is a relative floor that rises with the
    #               signal in the inner corona and divides real structure out.
    #
    # `noise_frac` is held at her lower bound: we denoise the master before this
    # runs, so the residual noise reaching the filter is smaller than the thesis
    # assumes and the 10-15% band is an upper estimate for us, not a target.
    _fnp = str(fnrgf_preset or "ours").strip().lower()
    if _fnp == "published":
        # Thesis p.80: "Setting omega = 30 and the attenuation coefficients Ak
        # linearly decreasing with step 0.05 and Ck by 0.1 is a setting that
        # always works without producing any artifacts."
        _fn_kw = dict(order=30, atte_ave=0.05, atte_dev=0.1)
    else:
        _fn_kw = dict(order=6, atte_ave=0.0, atte_dev=0.0)
    # 0.23.9: the input goes through the radius-growing blur first (nothing
    # inside OUTER_BLUR_RANGE[0] R is touched), and sqrt(Vn) is dosed to do
    # something -- see FNRGF_NOISE_FRAC.
    if _ob > 0.0:
        _Lob = radial_scale_blur(np.log10(np.clip(lum_dn, 1.0, None)), r, R,
                                 _ob * R, OUTER_BLUR_RANGE[0], OUTER_BLUR_RANGE[1],
                                 valid=valid)
        lum_fn = (10.0 ** _Lob).astype(np.float32)
        del _Lob
        progress.log(f"  FNRGF/tangential input: radius-growing blur, 0 px inside "
                     f"{OUTER_BLUR_RANGE[0]:g} R to {_ob * R:.1f} px at "
                     f"{OUTER_BLUR_RANGE[1]:g} R", None)
    else:
        lum_fn = lum_dn
    D = fnrgf_robust(lum_fn, r_rel, cy, cx, int(R) + 4,
                     mask=_pm, impulse=FNRGF_IMPULSE,
                     noise_frac=_fvn, dr=_dr, R_ref=R, **_fn_kw)
    _nl = getattr(fnrgf_robust, "last_noise", None)
    _nm = getattr(fnrgf_robust, "last_masked", 0)
    progress.log(
        f"  FNRGF: order {_fn_kw['order']}"
        + (f", attenuation {_fn_kw['atte_ave']:.2f}/{_fn_kw['atte_dev']:.2f} per "
           f"harmonic" if _fn_kw["atte_ave"] else ", hard order cutoff")
        + (f"; prominence samples dropped in {_nm} ring(s)" if _nm else "")
        + (f"; noise sqrt(Vn) {_fvn:.2f}x outer-field "
           f"residual ({_nl[0]:.4f} dex, {_nl[2]} rings)"
           if _nl and np.isfinite(_nl[0]) else ""), None)
    lstats["fnrgf"] = {"preset": _fnp, "order": _fn_kw["order"],
                       "atte_ave": _fn_kw["atte_ave"],
                       "atte_dev": _fn_kw["atte_dev"],
                       "impulse": FNRGF_IMPULSE,
                       "noise_frac": _fvn,
                       "masked_rings": int(_nm),
                       "sigma_outer": (round(_nl[0], 5)
                                       if _nl and np.isfinite(_nl[0]) else None)}
    np.save(os.path.join(wd, "fnrgf.npy"), D.astype(np.float32))
    del D

    # --- NAFE with a variable neighbourhood -------------------------------
    # The other two detail layers both need to be told where the Moon is: MGN
    # via `valid`, FNRGF via its radial fit. NAFE-VN needs no geometry at all.
    # Each pixel is ranked against its own neighbourhood, restricted to
    # neighbours of similar brightness, so the dark lunar plateau drops out of
    # the corona's statistics because it is dark, not because a circle was
    # drawn around it. Where the limb fit is imperfect this layer is unaffected.
    # NAFE REMOVED (2026-10-08): see render.NAFE_ENABLED. Not built; a
    # nafe.npy left by an older build is not loaded by the renderer.
    if NAFE_BUILD:                   # removed: nothing to say in the log (2026-10-10)
        progress.log("NAFE (variable neighbourhood)...", _DF["nafe"])
    try:
        if not NAFE_BUILD:
            raise _NafeOff()
        # combine=False: store E, the equalized field, NOT the paper's eq. 2
        # output B = (1-w) T_gamma + w E. B is their final display image and is
        # four fifths gamma transform at w = 0.2 -- as a detail layer it was a
        # second copy of the base image and diluted MGN and FNRGF with it. The
        # eq. 2 mix happens in render.py instead, where the composite envelope
        # is T_gamma and the nafeMix slider is w.
        # DEPARTURE FROM THE PAPERS, STATED AS ONE. Both NAFE papers open their
        # method section with "In this image the pixel values have a LINEAR
        # dependence on the intensity of the coronal emission" (2013 p.2, 2014
        # p.265) and never revisit it. We feed LOG luminance, and we high-pass
        # it first. Neither has any counterpart in either paper -- there is no
        # gradient removal, no log, and no lunar masking in their procedure;
        # NRGF and FNRGF appear in their introductions as ALTERNATIVE methods,
        # never as a NAFE pre-step. Both departures are defensible here (see the
        # measurements below and in nafe.py) but they are ours, and they mean no
        # published NAFE parameter transfers to this code by units alone.
        #
        # TESTED. All four combinations, same filter, reference bracket:
        #
        #   input                          1.05-1.30 R     1.30-1.80 R    1.80-2.60 R
        #   log + flatten (this)           0.191 (c0.97)   0.124 (c0.86)  0.079 (c0.53)
        #   log, no flatten                0.151 (c0.95)   0.106 (c0.84)  0.070 (c0.53)
        #   linear + flatten               1.120 (c0.85)   0.704 (c0.83)  0.133 (c0.58)
        #   linear, no flatten (as spec'd) 0.018 (c0.44)   0.000 (c0.81)  0.001 (c0.45)
        #
        # The papers' literal form COLLAPSES here -- 0.018 at the limb and
        # essentially zero beyond it. Their assumption is AIA data, whose
        # dynamic range is a few hundred to one; an eclipse corona spans 7 EV,
        # so a value window of fixed width on a linear axis either contains the
        # whole neighbourhood or none of it, depending on radius.
        #
        # `linear + flatten` scores six times higher than what we ship and is
        # the trap of the day: 1% of its pixels are pinned at the floor and the
        # layer is clipped to black and white. Variance is maximised by
        # binarising, which is why amp*coh rewards it.
        #
        # So both departures are justified, and now measured rather than
        # assumed. Log is what makes eps mean the same thing at every radius.
        #
        # Flatten the envelope first -- see NAFE_FLATTEN_R. The local mean is
        # built by normalized convolution over non-disc pixels only: a plain
        # Gaussian straddling the dark disc is what produced the black annulus.
        #
        # WHERE THE KERNEL CANNOT REACH. `gaussian_filter` truncates at 4 sigma
        # and runs separably, so its support is a SQUARE of half-width 4*_s --
        # 198 px at the reference geometry against a disc 618 px in radius. Past that
        # distance from the mask edge, `_den` is not small, it is EXACTLY 0, and
        # so is `_num`. Clamping _den and dividing then handed NAFE the disc
        # interior UNFLATTENED, on which a rank equaliser saturates: measured on
        # the reference run as a plateau at the layer's exact global maximum
        # (0.880797), bounded by the disc eroded by that square -- a rounded
        # square with corners on the axes, which is the "diamond" in the disc.
        # Predicted edge 424 px on the axes / 398 on the diagonals against 408 /
        # 365 measured. Masked out of the picture, but the layer is wrong there
        # and the fallback costs nothing: where the kernel reaches nothing, use
        # the global mean of the non-disc region, which is the best available
        # estimate of what the local mean would have been.
        # 0.23.9: THE INPUT IS THE FOURIER-FLATTENED LOG LUMINANCE, the same
        # `Lf` MGN uses, and THE LEVEL AXIS IS THE CORONA'S OWN RANGE.
        #
        # What the isotropic flatten did at the limb, measured on the
        # reference set as the layer's mean in shells outside the disc mask:
        # +0.13 at 0-4 px, +0.35 at 16-24 px, -0.20 at 52-76 px -- a bright
        # band and a dark trough round the whole Moon, because a 49 px
        # Gaussian cannot follow the corona's curvature at the limb and the
        # rank then equalises that residual. Per-radius mean plus two
        # harmonics can. Same shells with Lf: +0.12, -0.06, -0.04.
        #
        # And the axis: nafe_vn spans its levels from the 0.1-99.9 percentiles
        # of what it is given. With the old flatten that span was 2.45 dex --
        # set by the limb residual and the disc -- against a corona whose own
        # residual is 0.4 dex, so one of K=128 bins was 0.0079 dex, 25x the
        # pixel noise (0.0003 dex). Two consequences: the value window eps
        # (0.10 of the axis = 0.245 dex) restricted nothing within the
        # corona, and the noise smoothing sigma (2..12 sigma_A) was always
        # below half a bin, i.e. NAFE_NOISE_MULT has never had an effect on
        # this data. Corona-scaled axis and K=512: one bin is 0.0008 dex, the
        # window is 0.04 dex, and the noise term is live for the first time.
        # THE AXIS MUST HOLD THE WHOLE CORONA (recipe 3). Recipe 1 spanned
        # the 0.5-99.5 percentiles of r < 4 R -- a range the outer field
        # dominates by pixel count, so 8% of the pixels at 1.05-1.6 R fell
        # outside it. A pixel outside the axis has c_lo = c_mid (or c_hi =
        # c_mid) and its rank is exactly 0 or 1: solid white and black blobs
        # over the brightest streamer bases and the darkest gaps. Now the
        # 0.02-99.98 percentiles with 15% of the width on either side: no
        # pixel of the corona clips, one bin is 0.0013 dex (4x the pixel
        # noise), the noise term is still wider than a bin.
        # RECIPE 4: 0.23.8's input (below, verbatim) is the default again; the
        # Fourier-flattened input of recipes 1-3 is ECLIPSEFORGE_NAFE_INPUT=lf.
        if _nin != "lf":
            # THE FLATTEN FOLLOWS THE LIMB (LAYER_BUILD 7). The log luminance
            # keeps RISING for some 0.05 R outside the disc mask -- the Moon's
            # edge is smeared when the frames are locked on the corona (0.23.8),
            # and the brightest tiers' glare adds to it -- so an isotropic
            # 0.08 R Gaussian cannot follow it and leaves a radial hump in the
            # input: measured on one test set, -0.40 dex at 1.005 R,
            # +0.165 dex peaking at 1.065 R, back to 0 at 1.2 R, against
            # coronal structure of 0.03 dex. A rank filter puts that hump at
            # its maximum: the layer sat at 0.88 from 1.045 to 1.09 R and at
            # 0.12 inside -- a 22 px collar with hard edges round the whole
            # Moon, and the ring seen on three datasets. So the per-radius
            # mean of the log luminance, taken about the measured limb (r
            # minus the per-azimuth mask radius) with the disc excluded, is
            # subtracted FIRST; the isotropic flatten then runs on the
            # residual exactly as before. The mean follows any radial profile,
            # hump included, and removes nothing that varies with azimuth:
            # the residual's spread at 1.3-2 R is unchanged (0.0126 -> 0.0127
            # dex), the hump is gone (medians within 0.003 dex of 0 from
            # 1.035 R out), and the layer runs level from the limb outward.
            _rp = r - (np.asarray(Rmap, np.float32) - np.float32(R))
            _ib = np.clip(np.round(_rp).astype(np.int32), 0, None)
            _nb = int(_ib.max()) + 1
            _o = ~disc_m
            _cnt = np.bincount(_ib[_o], minlength=_nb).astype(np.float64)
            _sm = np.bincount(_ib[_o], weights=Ldn[_o].astype(np.float64), minlength=_nb)
            _pr = np.where(_cnt > 0, _sm / np.maximum(_cnt, 1), np.nan)
            _okb = np.nonzero(_cnt > 0)[0]
            if _okb.size:
                _pr[:_okb[0]] = _pr[_okb[0]]
                _ok = np.isfinite(_pr)
                _pr = np.interp(np.arange(_nb), np.nonzero(_ok)[0], _pr[_ok])
                _pr = ndimage.gaussian_filter1d(_pr, 1.5)
                _Lrad = np.interp(_rp.ravel(), np.arange(_nb), _pr).reshape(Ldn.shape).astype(np.float32)
            else:
                _Lrad = np.zeros_like(Ldn)
            del _rp, _ib, _o, _cnt, _sm, _pr
            _Lin = (Ldn - _Lrad).astype(np.float32)
            del _Lrad
            _s = max(NAFE_FLATTEN_R * R, 4.0)
            _w = (~disc_m).astype(np.float32)
            _num = _pgauss(_Lin * _w, _s)
            _den = _pgauss(_w, _s)
            _glob = float(np.sum(_Lin * _w) / max(float(np.sum(_w)), 1.0))
            del _w
            # 1e-3 not 1e-6: below about a thousandth of full weight the quotient is
            # a handful of far-field pixels amplified by three orders of magnitude,
            # which is noise, not a local mean.
            _thin = _den < 1e-3
            np.maximum(_den, 1e-6, out=_den)
            _num /= _den
            del _den
            _nthin = int(_thin.sum())
            if _nthin:
                _num[_thin] = _glob
            del _thin
            _Lnf = (_Lin - _num).astype(np.float32)
            del _num, _Lin
            if _nthin:
                progress.log(f"  NAFE flatten: global mean used for "
                             f"{100.0 * _nthin / _Lnf.size:.1f}% of the frame "
                             f"(>{4 * _s:.0f} px from open sky)", None)
            # THE DISC IS NOT PART OF THE STATISTICS (LAYER_BUILD 8). nafe_vn
            # took every finite pixel as valid, so the disc interior -- a
            # quarter of the pixels near the limb, holding nothing but the
            # flatten's fill plus noise -- set the level axis, the noise
            # sigma and the knee's median/MAD. Measured on one test
            # set after the exact-edge merge: the layer's median ran 0.88,
            # 0.19, 0.51, 0.39, 0.72 in bands from the mask edge to +40 px
            # (a bright line, a dark band, a plateau, a rise), and the corona
            # inside 1.3 R sat on the rails (sd 0.28). With the disc out of
            # the statistics the same input gives 0.41-0.49 level from +6 px
            # out and sd 0.15 -- ranks, not clipping. The first 3 px outside
            # the mask go too: the lunar edge's own profile (mountains, the
            # edge spread) is +-0.1 dex there against 0.03 dex of corona, and
            # ranked it dragged the next 10 px down. Those 3 px are returned
            # at 0.5 (neutral) and sit under the render's disc edge ramp.
            _nvalid = (~disc_m) & (r >= np.asarray(Rmap, np.float32) + 3.0)
            # THE TAILS ARE ROLLED INTO THE AXIS, NOT CLIPPED (LAYER_BUILD 11,
            # the sharp-edged blobs, 2026-10-06). The level axis is the
            # 0.1-99.9 percentile range, so by construction 0.1 % of the pixels
            # at each end fall outside it, sit at x = 0 or 1, and rank EXACTLY
            # 0 or 1 -- and they are not scattered: they are the deepest dark
            # lanes and brightest knots, so they print as flat black and white
            # plateaus with hard borders. Measured on the reference stack: 0.10 %
            # of the valid pixels on each rail, up to 1-2 % locally, at the dark
            # blob NE of the Moon and the vertical edge SW of it. Now the part
            # beyond each end is rolled off with a tanh into an extra 10 % of
            # the axis -- monotone, so the order of those pixels survives and
            # they get real ranks -- and K and the value window are scaled so a
            # bin and eps keep their width in log units: inside the old axis the
            # layer is unchanged (median |change| 0.0003). On the rails: 0.10 %
            # -> 0.003 %.
            _v = _Lnf[_nvalid]
            _p_lo, _p_hi = (float(x) for x in np.percentile(_v, [0.1, 99.9]))
            del _v
            _span, _K, _eps = None, NAFE_K, NAFE_EPS
            if np.isfinite(_p_lo) and np.isfinite(_p_hi) and _p_hi > _p_lo:
                _mw = NAFE_TAIL * (_p_hi - _p_lo)
                _t = _Lnf < _p_lo
                _Lnf[_t] = _p_lo - _mw * np.tanh((_p_lo - _Lnf[_t]) / _mw)
                _t = _Lnf > _p_hi
                _Lnf[_t] = _p_hi + _mw * np.tanh((_Lnf[_t] - _p_hi) / _mw)
                del _t
                _span = (_p_lo - _mw, _p_hi + _mw)
                _K = int(round((NAFE_K - 1) * (1 + 2 * NAFE_TAIL))) + 1
                _eps = NAFE_EPS / (1 + 2 * NAFE_TAIL)
            nv = nafe_vn(_Lnf, K=_K, gamma=NAFE_GAMMA, combine=False,
                         sigma_sp=max(NAFE_NEIGH_R * R, 1.0),   # nafe_vn divides by `grid` itself
                         noise_mult=NAFE_NOISE_MULT, valid=_nvalid,
                         eps_frac=_eps, kernel="gauss", grid=NAFE_GRID, span=_span)
            del _nvalid
            np.save(os.path.join(wd, "nafe.npy"), nv.astype(np.float32))
            del _Lnf
            lstats["nafe"] = {"K": NAFE_K, "eps": NAFE_EPS, "layer": "E",
                              "flatten_px": round(max(NAFE_FLATTEN_R * R, 4.0), 1),
                              "flatten": "per-radius mean about the limb, then normalized convolution, disc excluded",
                              "stats": "disc and the first 3 px outside the mask excluded",
                              "noise_mult": NAFE_NOISE_MULT,
                              "neigh_px": round(max(NAFE_NEIGH_R * R, 1.0), 1),
                              }
        else:
            _cor = valid & (r < 4.0 * R)
            _lo = float(np.percentile(Lf[_cor], 0.02))
            _hi = float(np.percentile(Lf[_cor], 99.98))
            _mg = 0.15 * (_hi - _lo)
            _lo, _hi = _lo - _mg, _hi + _mg
            del _cor
            # THE INPUT IS THE SAME RADIUS-GROWING BLUR FNRGF'S IS, and the
            # OUTPUT FADES where the measurement says the 16-32 px band -- the
            # scale a 0.016 R neighbourhood enhances -- carries no structure.
            # A rank filter fills its range with whatever is there: on the
            # reference set the outer field's grain fell 0.047 -> 0.024 at
            # 2-2.5 R with the blur and the 3-12 px band ROSE 0.044 -> 0.070,
            # because the rank then equalised the coarser noise instead. The
            # noise term (NAFE_NOISE_MULT) cannot reach it either: it is sized
            # to the pixel noise, and after the denoise the local histogram is
            # set by 4-16 px residue several times wider. So NAFE stops where
            # its scales stop showing the corona, like MGN's fine scales.
            _Lin = Lf
            if _ob > 0.0:
                _Lin = radial_scale_blur(Lf, r, R, _ob * R, OUTER_BLUR_RANGE[0],
                                         OUTER_BLUR_RANGE[1], valid=valid)
            _nfade = None
            if _do_fade:
                _nb = 3                                           # the 16-32 px band
                _ne = _ext[_nb] if (_fade_mode != "fixed" and _nb < len(_ext)) else 2.0
                if _ne is not None:
                    _nra = max(float(_ne) + 0.3, 1.3)
                    _nfade = np.clip((_nra + 0.9 - r / R) / 0.9, 0.0, 1.0).astype(np.float32)
            progress.log(f"  NAFE: flattened log luminance"
                         f"{' (outer-blurred)' if _ob > 0.0 else ''}; levels "
                         f"{_lo:+.3f}..{_hi:+.3f} dex (corona, r < 4 R), "
                         f"{NAFE_K_LF} levels"
                         + (f"; fade {_nra:.1f}-{_nra + 0.9:.1f} R"
                            if _nfade is not None else "; no fade"), None)
            nv = nafe_vn(_Lin, K=NAFE_K_LF, gamma=NAFE_GAMMA, combine=False,
                         sigma_sp=max(NAFE_NEIGH_R * R, 1.0),   # nafe_vn divides by `grid` itself
                         noise_mult=NAFE_NOISE_MULT,
                         eps_frac=NAFE_EPS, kernel="gauss", grid=NAFE_GRID,
                         valid=valid, span=(_lo, _hi))
            if _Lin is not Lf:
                del _Lin
            _nfade_on = _nfade is not None
            if _nfade_on:
                nv = (0.5 + (nv - 0.5) * _nfade).astype(np.float32)
            del _nfade
            np.save(os.path.join(wd, "nafe.npy"), nv.astype(np.float32))
            lstats["nafe"] = {"K": NAFE_K_LF, "eps": NAFE_EPS, "layer": "E",
                              "input": "fourier-flattened log luminance (as MGN)"
                                       + (", outer-blurred" if _ob > 0.0 else ""),
                              "axis_dex": [round(_lo, 4), round(_hi, 4)],
                              "noise_mult": NAFE_NOISE_MULT,
                              "neigh_px": round(max(NAFE_NEIGH_R * R, 1.0), 1),
                              "fade_R": ([round(_nra, 2), round(_nra + 0.9, 2)]
                                         if _nfade_on else None),
                              }
        del nv
    except _NafeOff:
        pass
    except Exception as e:
        progress.log(f"[warn] NAFE layer not built ({e})", None)
        np.save(os.path.join(wd, "nafe.npy"), np.full((H, W), 0.5, np.float32))
    del Lf
    del r_rel                   # the limb-relative radius is not needed past here
    # THE PARTIAL-CONVOLUTION UNSHARP-MASK SET. Built HERE, before `lum_dn` is released:
    # calling it after that `del` raised UnboundLocalError at the end of an
    # 18-minute stack, which is the worst possible place to find a typo.
    # Everything it needs is also on disk, so
    # it is written as a function that can also be called on an ALREADY STACKED
    # work directory -- see build_pconv. The same argument build_pconv makes:
    # it would be absurd to charge someone a 13-minute re-stack for a layer that
    # is one transform of data they already have.
    # MEMORY FOR THE POLAR BLUR (audit 2026-10-10): the five masks and their
    # coverages are 1.75 GB on a 44 Mpx merge and the polar bands another
    # ~1 GB on top; everything this function still holds that the blur does
    # not need is released here and re-read or recomputed after (seconds).
    del Ldn
    _pconv_raw = (os.environ.get("ECLIPSEFORGE_PCONV_DENOISED") != "1"
                 or os.environ.get("ECLIPSEFORGE_PCONV_NODENOISE") == "1")
    if _pconv_raw:
        lum_dn = None           # build_pconv reloads the raw merge itself
    del lum, r, Rmap
    if partialconv:
        lstats["pconv"] = build_pconv(wd, progress, lum_dn=lum_dn, disc=disc_m,
                                    prom=_pm, cy=cy, cx=cx, frac=_DF["pconv"],
                                    R=R)
    else:
        # PARTIAL CONVOLUTION OFF. It is the most expensive layer in the run --
        # about half the wall clock on a 24 Mpx merge, because the polar blur
        # is taken in radial bands -- and nothing else depends on it: the
        # renderer already hides its controls and its view when the workdir has
        # no masks (GEO.hasPconv), so the composite is exactly the same picture
        # with the Partial convolution sliders at zero. Off is for finding the
        # rest of the settings quickly; turn it back on for the final run.
        # Any masks from an earlier run are removed rather than left behind:
        # they were built on a different merge and the renderer cannot tell.
        for _f in ("pconv.npy", "pconv_log.npy", "pconv_sigma.npy"):
            _fp = os.path.join(wd, _f)
            if os.path.exists(_fp):
                try:
                    os.remove(_fp)
                except OSError:
                    pass
        lstats["pconv"] = None
        progress.log("[warn] partial convolution: off (setting), layer skipped; "
                     "enable for final render", _DF["tangential"])

    del lum_dn
    lum = np.load(merge_lum_path(wd))
    r = np.sqrt(yy * yy + xx * xx)

    lstats.update(build_inner_corona(wd, progress, denoise=denoise))

    # prominence gate v4: Halpha COLOUR detection in a single fast tier.
    # Prominences are deep red; chromosphere glare and corona are not.
    prgb_path = os.path.join(wd, "prom_rgb.npy")
    gate = np.zeros((H, W), np.float32)
    if os.path.exists(prgb_path):
        prgb = np.load(prgb_path).astype(np.float32)   # half-res HxWx3
        if not np.isfinite(prgb).all():
            progress.log("[odd] prominence stack: non-finite samples, "
                         "sanitising", None)
            prgb = np.nan_to_num(prgb, nan=0.0, posinf=0.0, neginf=0.0)
        Rc = _pgauss(prgb[:, :, 0], 2)
        GB = _pgauss(0.5 * (prgb[:, :, 1] + prgb[:, :, 2]), 2)
        redness = Rc / np.maximum(GB, 1e-3)
        h2, w2 = redness.shape
        yyh = np.arange(h2, dtype=np.float32)[:, None] - cy / 2
        xxh = np.arange(w2, dtype=np.float32)[None, :] - cx / 2
        # the prominence stack is a single tier, whose Moon sits where THAT
        # tier's Moon sits; use its own limb, not the merged one
        pg = geo.get("prom_geom")
        if pg:
            pcy, pcx = pg["cy"], pg["cx"]
            yyh = np.arange(h2, dtype=np.float32)[:, None] - pcy
            xxh = np.arange(w2, dtype=np.float32)[None, :] - pcx
            rh = np.sqrt(yyh * yyh + xxh * xxh)
            Rh = limb_radius_map(np.asarray(pg["prof"], np.float32),
                                 (h2, w2), pcy, pcx)
        else:
            rh = np.sqrt(yyh * yyh + xxh * xxh)
            Rh = (limb_radius_map(np.asarray(prof, np.float32) / 2.0,
                                  (h2, w2), cy / 2, cx / 2)
                  if prof else np.float32(R / 2))
        # reference redness = the corona's own colour in the ring around the
        # limb, so the gate is white-balance independent; threshold from a
        # robust spread rather than a fixed multiplier
        # The gate window is a fraction of the disc, not a pixel count. The
        # 4/60/8/6/70/25 half-res px it used are 0.013/0.194/0.026/0.019/0.226/
        # 0.081 of the reference lunar radius (310 half-res px), and these
        # coefficients reproduce those numbers to within 0.15 px on that set.
        # Left absolute, on a 150 px disc the same window reaches 0.4 R above
        # the limb: the gate then covers inner-corona loops and promGain
        # brightens them as if they were prominences, while the widened
        # reference annulus inflates its own MAD and pushes the threshold past
        # anything real.
        _Rs = float(np.median(np.asarray(Rh, np.float32)))
        annh = (rh > Rh - 0.013 * _Rs) & (rh < Rh + 0.194 * _Rs)
        lumh = 0.2126 * prgb[:, :, 0] + 0.7152 * prgb[:, :, 1] + 0.0722 * prgb[:, :, 2]
        sel = redness[annh & (lumh > np.percentile(lumh[annh], 20))]
        if sel.size > 1000:
            med = float(np.median(sel))
            mad = 1.4826 * float(np.median(np.abs(sel - med))) + 1e-4
            t0 = max(med + 3.0 * mad, 1.22 * med)
            t1 = max(med + 8.0 * mad, 1.70 * med)
            progress.log(f"prominence colour: corona R/GB {med:.2f}, "
                         f"threshold {t0:.2f}-{t1:.2f}", None)
            lstats["prom"] = {"med_red": med, "t0": t0, "t1": t1}
            g = np.clip((redness - t0) / (t1 - t0), 0, 1)
            g *= _ss(np.clip((rh - (Rh - 0.026 * _Rs)) / (0.019 * _Rs), 0, 1))
            g *= _ss(np.clip(((Rh + 0.226 * _Rs) - rh) / (0.081 * _Rs), 0, 1))
            # UNION with the merge-based detection (promlayer.detect, 0.23.10
            # lab). This gate reads the redness of one fast tier; on the reference
            # set it covered 4 of the 15 prominences the merge shows, and missed
            # the 52 px one at 68 deg entirely. The promdet layer below is scaled
            # inside this gate too, so it now reaches them as well.
            try:
                from . import promlayer as _pl
                _nd = _pl.detect(wd, geo, (H, W),
                                 log=lambda m: progress.log(m, None))
                if _nd is not None:
                    _nh = _nd[:2 * h2, :2 * w2].reshape(h2, 2, w2, 2).mean(axis=(1, 3))
                    _before = int((g > 0.3).sum())
                    g = np.maximum(g, _nh / 1.6)     # *1.6 below brings it to full
                    lstats.setdefault("prom", {})["merge_detect_px"] = int((_nd > 0.3).sum())
                    progress.log(f"  prominence gate: {_before * 4 / 1e3:.1f}k px from tier "
                                 f"redness, {int((g > 0.3).sum()) * 4 / 1e3:.1f}k px with "
                                 f"merge-based detection", None)
                    del _nd, _nh
            except Exception as _e:
                progress.log(f"[warn] merge-based prominence detection not used ({_e})", None)
            g = _pgauss(g, 2)
            gate = _fit(np.clip(g * 1.6, 0, 1).repeat(2, 0).repeat(2, 1), (H, W))
            gate = _pgauss(gate, 2)
            # ...and the prominences' own fine structure, which no corona layer
            # can carry. See prominence_detail.
            try:
                _pd = prominence_detail(prgb[:, :, 0], g)
                _pdf = _fit(_pd.repeat(2, 0).repeat(2, 1), (H, W))
                del _pd
                _pdf = _pgauss(_pdf, 1.0)
                np.save(os.path.join(wd, "promdet.npy"), _pdf.astype(np.float32))
                lstats["prom"]["detail_layer"] = True
                progress.log("[ok] prominence detail layer: H-alpha tier red "
                             "channel, gated", None)
                del _pdf
            except Exception as _e:
                progress.log(f"[warn] prominence detail layer not built ({_e})", None)
        else:
            progress.log("[warn] prominence colour: too few limb samples", None)
    if "prom" in lstats:
        lstats["prom"]["area_px"] = int((gate > 0.3).sum())
        # ...and how much of it survives the disc mask. A prominence flagged
        # UNDER the mask contributes nothing to the picture, so a report that
        # counts it is telling the user they have prominences they cannot see.
        # Measured on an imported HDR (a stack of 327 frames from another stacking program):
        # 60 px flagged, every one of them between 0.97 and 1.01 R -- at or
        # inside the limb -- and 0 px visible. Beyond 1.02 R the highest
        # R/(G+B)/2 anywhere out to 1.3 R is 1.33 against a 1.35 threshold, so
        # there is no H-alpha excess left in that file to find.
        #
        # That is the gate reporting the file correctly, not misfiring. The
        # file's own embedded header says why it could not be otherwise: two
        # GHS stretches (amount 145.65 and 7.57) and an SCNR green subtraction
        # at full strength, all applied before export. What reaches the import
        # is a picture, and a picture no longer carries the chromosphere's
        # colour separately from the corona's. Lowering the threshold would
        # gate on noise; the report should say what happened instead.
        lstats["prom"]["area_visible_px"] = int(((gate > 0.3) & ~disc_m).sum())
    np.save(os.path.join(wd, "prom.npy"), gate.astype(np.float32))
    del gate
    # A FAILED BUILD MUST NOT LEAVE THE OLD FILE: the renderer loads whatever
    # is there, so a layer from the previous recipe (or stack) would show as
    # if it were current (audit 2026-10-10)
    try:
        progress.log("inner detail (loops near the limb)...", None)
        lstats["inner_detail"] = build_inner_detail(wd, geo, progress)
    except Exception as _e:
        progress.log(f"[warn] inner detail layer not built ({_e})", None)
        _rm_quiet(os.path.join(wd, INNER_DETAIL_FILE))
    try:
        progress.log("filament detail (per-scale, noise-limited)...", None)
        lstats["band_detail"] = build_band_detail(wd, geo, progress)
    except Exception as _e:
        progress.log(f"[warn] filament detail layer not built ({_e})", None)
        _rm_quiet(os.path.join(wd, BAND_DETAIL_FILE))
        _rm_quiet(os.path.join(wd, BAND_FINE_FILE))
    try:
        progress.log("thread detail (direction-aware)...", None)
        lstats["thread_detail"] = build_thread_detail(wd, geo, progress)
    except Exception as _e:
        progress.log(f"[warn] thread detail layer not built ({_e})", None)
        _rm_quiet(os.path.join(wd, THREAD_FILE))

    progress.log("tangential filter...", _DF["tangential"])
    _tangential_filter(wd, lum, r, cy, cx, R, disc_m, outer_blur=(_ob * R, OUTER_BLUR_RANGE))

    ep = os.path.join(wd, "earth.npy")
    if earthshine:
        progress.log("earthshine layer...", _DF["earth"])
        _earthshine(wd, r, cy, cx, R)
    elif os.path.exists(ep):
        os.remove(ep)
    return lstats


# THE INNER DETAIL LAYER (2026-10-10: the innermost corona is "mostly
# white and overprocessed" next to the references). Measured on the reference
# stack against two published renders of the same eclipse: the
# small structure close to the limb is 2-3x weaker, the coarse mottle as strong
# or stronger -- while the stack carries that structure well above its noise.
#   * band: a difference of Gaussians of the log corona (stars and prominences
#     already lifted out), sigma 2 and 5 px at R = 617 (6-12 px structure); a
#     finer 1-3.5 px band brought out a regular radial striation all round the
#     limb that read as wrong (it is in the light -- two raw frames share it
#     registered on the sky, not on the sensor -- but too even to show);
#   * the mean per 1 px ring is taken out first, so the corona's own steep
#     fall-off is not drawn as a ring; normalised convolution leaves the Moon out
#     by the measured limb, and the layer eases in over 3 % R above it;
#   * gate: erf(|band| / (2 sigma)), sigma the band's own noise from the finest
#     band in 32 px tiles -- the layer fades out where grain takes over;
#   * rays damped: where the band varies only across the radius (straight
#     radial rays) the gate is cut by 80 %, loops and arcs keep it;
#   * full to 1.3 R, nothing beyond 2.2 R, nothing under the prominences.
# Stored in log units; the render multiplies the finished picture by
# exp(gain x layer), so the colour is kept.
#: PER-LAYER BUILD NUMBERS for the two layers that need nothing but the
#: cached corona (audit 2026-10-10, B6): a change to one of them used to cost
#: the whole ~10 min rebuild (builds 22-26 in one day). The server compares
#: these with report.json's layer_recipe.fast and rebuilds only what moved
#: (rebuild_fast); LAYER_BUILD still forces everything.
FAST_BUILDS = {"inner_detail": 4, "band_detail": 7, "thread_detail": 3}
# thread_detail 3: the limb-relative radial profile taken out of the bands; the direction map reaches the rim (2026-11-25)
# thread_detail 2: the direction map thread_dir.npz saved alongside (Statistics tab, 2026-11-25)
# thread_detail 1: the direction-aware thread layer (thread_detail.npy, 2026-11-25)
# band_detail 7: radial profile past the frame edge per sector (sector_balanced_profile, 2026-11-12)
# band_detail 6: the fine-only filament layer (band_detail_fine.npy) built in the same pass (2026-10-12)
# inner_detail 2: band noise measured against the merge-noise map (audit D2); sigmas floored at 1.2 px (D3)
# band_detail 2: sigmas floored at 1.2 px and kept an octave apart (D3)
# band_detail 3: the limb-relative radial profile removed before the bands (no dark collar 10-40 px outside the limb, 2026-10-11)
# inner_detail 3, band_detail 4: fade-in at the limb 1 px + 4 px instead of 3 px + 0.03 R (no smooth pale strip, 2026-10-11)
# inner_detail 4, band_detail 5: both start at the rim peak, not on the limb ramp (no chain of bright dashes, 2026-10-11)


def fast_stale(wd):
    """The fast layers whose build number in report.json is behind."""
    try:
        _rj = json.load(open(os.path.join(wd, "report.json")))
        have = (_rj.get("layer_recipe") or {}).get("fast") or {}
    except Exception:
        return []
    return [k for k, v in FAST_BUILDS.items() if int(have.get(k, 0)) < v]


def rebuild_fast(wd, progress, which=None):
    """Rebuild only the inner-detail, filament-detail and thread-detail layers
    from the cached corona; returns the stats to merge into report.json."""
    geo = json.load(open(os.path.join(wd, "geometry.json")))
    which = list(which) if which else list(FAST_BUILDS)
    lstats = {}
    if "inner_detail" in which:
        try:
            progress.log("inner detail (loops near the limb)...", None)
            lstats["inner_detail"] = build_inner_detail(wd, geo, progress)
        except Exception as _e:
            progress.log(f"[warn] inner detail layer not built ({_e})", None)
            _rm_quiet(os.path.join(wd, INNER_DETAIL_FILE))
    if "band_detail" in which:
        try:
            progress.log("filament detail (per-scale, noise-limited)...", None)
            lstats["band_detail"] = build_band_detail(wd, geo, progress)
        except Exception as _e:
            progress.log(f"[warn] filament detail layer not built ({_e})", None)
            _rm_quiet(os.path.join(wd, BAND_DETAIL_FILE))
            _rm_quiet(os.path.join(wd, BAND_FINE_FILE))
    if "thread_detail" in which:
        try:
            progress.log("thread detail (direction-aware)...", None)
            lstats["thread_detail"] = build_thread_detail(wd, geo, progress)
        except Exception as _e:
            progress.log(f"[warn] thread detail layer not built ({_e})", None)
            _rm_quiet(os.path.join(wd, THREAD_FILE))
    lstats["layer_recipe_fast"] = {k: FAST_BUILDS[k] for k in which}
    return lstats


def _rm_quiet(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


INNER_DETAIL_FILE = "inner_detail.npy"
INNER_DETAIL_SIGMAS = (2.0, 5.0)        # px at R = 617
INNER_DETAIL_RAY_DAMP = 0.8


def _rim_edge(lum, r, Rm, R, margin, cap_R=0.04):
    """The inner-detail and filament layers' own inner edge, in units of R
    (a map like Rm): the disc mask or the RIM PEAK, whichever is further out.

    The disc mask sits mid-way up the limb's ramp (margin 4.4 px on one
    test set, where the corona's brightness keeps rising until ~6-8 px out:
    the limb blur against the steep falloff). Inside the peak the light is the
    blurred lunar edge, and the edge's position wobbles by tenths of a pixel
    round the Moon (the real lunar limb profile, the tiers' residual
    registration): on a ramp that rises 50 %/px that is a large local residual,
    and the 2-12 px bands, at gains of 6-9 near the limb, printed it as a chain
    of bright dashes 10-20 px outside the limb (one test set, 2026-10-11). So
    the layers start where the ramp ends: the peak of the median radial
    profile about the measured limb, found in 0.5 px bins, capped at 0.04 R."""
    d = (r - Rm) * np.float32(R) + np.float32(margin)          # px from the fitted limb
    sel = (d > 0) & (d < cap_R * R + 4) & np.isfinite(lum) & (lum > 0)
    if sel.sum() < 2000:
        return Rm, margin
    db = np.clip((d[sel] * 2).astype(np.int32), 0, None)
    lv = np.log(np.maximum(lum[sel], 1e-12)).astype(np.float64)
    n = np.bincount(db); s_ = np.bincount(db, lv)
    prof = np.where(n > 20, s_ / np.maximum(n, 1), -np.inf)
    prof = ndimage.uniform_filter1d(np.where(np.isfinite(prof), prof, np.nanmin(prof[np.isfinite(prof)])), 3)
    pk = float(np.argmax(prof)) / 2.0 + 0.5
    pk = float(np.clip(pk, margin, cap_R * R))
    return np.maximum(Rm, Rm + np.float32((pk - margin) / R)), pk


#: where the inner-detail and filament layers start outside the disc mask,
#: and over how many px they fade in (see the note at `ti` in either builder)
DETAIL_LIMB_PAD_PX = 1.0
DETAIL_LIMB_EASE_PX = 4.0


def build_inner_detail(wd, geo, progress=None, k=2.0, tile=32, r_full=1.3, r_zero=2.2, ease=None):
    from scipy.special import erf as _erf
    from . import promlayer as _plm
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    lp = os.path.join(wd, _plm.CORONA_LUM)
    if not os.path.exists(lp):
        lp = merge_lum_path(wd)
    lum_m = np.load(lp, mmap_mode="r")
    Hf, Wf = lum_m.shape
    h = int(np.ceil((r_zero + 0.15) * R))
    y0, y1 = max(0, int(cy) - h), min(Hf, int(cy) + h)
    x0, x1 = max(0, int(cx) - h), min(Wf, int(cx) + h)
    lum = np.asarray(lum_m[y0:y1, x0:x1], np.float32)
    H, W = lum.shape
    sc = R / 617.0
    # resolution floor (audit D3): the sigmas scale with R, and on a short-focal-length
    # set (R 151) the fine one fell below 1 px -- demosaic texture with a
    # gain of 6-8. Nothing resolves below ~1.4 px, so the bands stop there.
    s0 = max(0.7 * sc, SIGMA_FLOOR_PX * 0.5)
    s1 = max(INNER_DETAIL_SIGMAS[0] * sc, SIGMA_FLOOR_PX)
    s2 = max(INNER_DETAIL_SIGMAS[1] * sc, 2.0 * SIGMA_FLOOR_PX)
    yy = np.arange(H, dtype=np.float32)[:, None] - (cy - y0)
    xx = np.arange(W, dtype=np.float32)[None, :] - (cx - x0)
    rp = np.sqrt(yy * yy + xx * xx)
    r = rp / R
    prof = geo.get("limb_prof")
    if prof:
        Rm = limb_radius_map(np.asarray(prof, np.float32), (H, W), cy - y0, cx - x0,
                             float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))) / R
    else:
        Rm = np.float32(float(geo.get("Rmask", R + 4.0)) / R)
    _mg = float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))
    Rm, _pk = _rim_edge(lum, r, Rm, R, _mg)        # start past the rim peak (see _rim_edge)
    v = (r >= Rm).astype(np.float32)
    lY = np.log(np.maximum(lum, 1e-12)).astype(np.float32)
    del lum
    # 0.25.1 lab, build 23: the ring statistics follow the limb (distance from
    # the per-angle mask edge, not from the centre), and the profile is
    # smoothed as sum/count, so the empty bins inside the Moon do not pull it
    # down. With rings about the centre the limb, which sits up to ~10 px
    # further out at some angles, left a residual the band-pass turned into a
    # thin dark ring 8-20 px outside the limb (about -10 % at gain 1.25).
    rb = np.clip((rp - Rm * R + 16.0).astype(np.int32), 0, int(r_zero * R) + 8)
    vv = v > 0
    cnt = np.bincount(rb[vv], minlength=rb.max() + 1)
    sm_ = np.bincount(rb[vv], weights=lY[vv], minlength=rb.max() + 1)
    pr = (ndimage.uniform_filter1d(sm_.astype(np.float64), 3)
          / np.maximum(ndimage.uniform_filter1d(cnt.astype(np.float64), 3), 1e-9))
    lY = (lY - pr[rb].astype(np.float32)) * v
    def nc(s):
        return _pgauss(lY, s) / np.maximum(_pgauss(v, s), 1e-3)
    fine0 = (lY - nc(s0)) * v
    band = (nc(s1) - nc(s2)) * v
    rng = np.random.default_rng(0)
    w = rng.standard_normal((256, 256)).astype(np.float32)
    rf = (w - _pgauss(w, s0))[32:-32, 32:-32].std()
    rbw = (_pgauss(w, s1) - _pgauss(w, s2))[32:-32, 32:-32].std()
    ty, tx = H // tile, W // tile
    ft = np.abs(fine0[:ty * tile, :tx * tile]).reshape(ty, tile, tx, tile)
    vt = v[:ty * tile, :tx * tile].reshape(ty, tile, tx, tile)
    sig = np.zeros((ty, tx), np.float32)
    for i in range(ty):
        for j in range(tx):
            m = vt[i, :, j, :] > 0
            if m.sum() > 64:
                sig[i, j] = 1.4826 * np.median(ft[i, :, j, :][m])
    del ft, vt, fine0
    sig = _pgauss(ndimage.grey_dilation(sig, 3), 1.0)
    sigm = ndimage.zoom(sig, (H / ty, W / tx), order=1)[:H, :W]
    if sigm.shape != (H, W):
        sigm = np.pad(sigm, ((0, H - sigm.shape[0]), (0, W - sigm.shape[1])), mode="edge")
    # THE BAND'S NOISE, MEASURED (audit 2026-10-10, D2). The gate assumed the
    # band carries the finest residual's noise scaled as WHITE noise would
    # scale (rbw / rf); the merge's noise is not white -- it has been through
    # a cubic resample, a demosaic and the tier feathering -- and the band's
    # real noise was ~3x that prediction, so the gate was nearly inert. Now,
    # as the filament-detail layer does: the 5th percentile over 32 px tiles
    # of the band's MAD against the merge-noise map, which is the tiles with
    # no structure, i.e. noise alone. Falls back to the white-noise ratio
    # when there is no merge-noise map (old caches).
    noise_fac = float(rbw / rf)
    noise_src = "white-noise ratio"
    nzp = os.path.join(wd, "merge_noise.npy")
    if os.path.exists(nzp):
        try:
            N = np.asarray(np.load(nzp, mmap_mode="r")[y0:y1, x0:x1], np.float32)
            N = np.where(np.isfinite(N), N, 1.0)
            bt = np.abs(band[:ty * tile, :tx * tile]).reshape(ty, tile, tx, tile)
            nt = N[:ty * tile, :tx * tile].reshape(ty, tile, tx, tile)
            vt2 = v[:ty * tile, :tx * tile].reshape(ty, tile, tx, tile).min(axis=(1, 3)) > 0.5
            rt = r[tile // 2::tile, tile // 2::tile][:ty, :tx]
            sel = vt2 & (rt > 1.1) & (rt < r_zero)
            if sel.sum() >= 50:
                _mad = 1.4826 * np.median(bt.transpose(0, 2, 1, 3).reshape(ty, tx, -1)[sel], axis=1)
                _nt = np.median(nt.transpose(0, 2, 1, 3).reshape(ty, tx, -1)[sel], axis=1)
                wk = float(np.percentile(_mad / np.maximum(_nt, 1e-9), 5))
                if np.isfinite(wk) and wk > 0:
                    # the band's own sigma map: factor x merge noise (ln units)
                    Nn = _pgauss(N, 2.0 * s2) * np.float32(wk)
                    _zone = (r > 1.1) & (r < r_zero) & (v > 0)
                    _old = float(np.median((sigm * noise_fac)[_zone]))
                    _new = float(np.median(Nn[_zone]))
                    del _zone
                    sigm = Nn
                    noise_fac = 1.0
                    noise_src = f"measured, {_new / max(_old, 1e-12):.1f}x the white-noise estimate"
            del bt, nt
        except Exception as _e:
            noise_src = f"white-noise ratio ({_e})"
    if progress is not None:
        progress.log(f"  inner detail: band noise {noise_src}", None)
    gate = _erf(np.abs(band) / np.maximum(k * sigm * noise_fac, 1e-9)).astype(np.float32)
    # rays damped: structure varying only across the radius
    bs = _pgauss(band, 0.7 * sc)
    gy_, gx_ = np.gradient(bs)
    rr_ = np.maximum(rp, 1.0)
    uy, ux = yy / rr_, xx / rr_
    gr = gx_ * ux + gy_ * uy
    gt = -gx_ * uy + gy_ * ux
    Tt = _pgauss(gt * gt, 1.5 * s2)
    Tr = _pgauss(gr * gr, 1.5 * s2)
    aniso = np.clip((Tt - Tr) / (Tt + Tr + 1e-20), 0, 1)
    gate *= (1.0 - INNER_DETAIL_RAY_DAMP * aniso).astype(np.float32)
    del bs, gy_, gx_, gr, gt, Tt, Tr, aniso
    tr = np.clip((r_zero - r) / (r_zero - r_full), 0, 1)
    tr = tr * tr * (3 - 2 * tr)
    # THE FADE-IN AT THE LIMB (2026-10-11): was 3 px past the mask then a
    # 0.03 R ramp -- 14 px on one test set's Moon, 19 px on another's -- so
    # the layers' texture stopped 10-20 px short of the limb, the strip read
    # as a smooth pale band, and the inner layer's texture piled up at the
    # end of the ramp (2x the normal strength at 16-20 px): a collar with an
    # edge (one test set). Both layers remove the limb-relative radial profile
    # and exclude the disc by normalised convolution, so the ramp only has to
    # hide the last pixels of the edge: DETAIL_LIMB_PAD_PX, then
    # DETAIL_LIMB_EASE_PX.
    _ease = (float(ease) if ease is not None else DETAIL_LIMB_EASE_PX / R)
    ti = np.clip((r - Rm - DETAIL_LIMB_PAD_PX / R) / _ease, 0, 1)
    ti = ti * ti * (3 - 2 * ti)
    F = band * gate * tr * ti
    pp = os.path.join(wd, "prom.npy")
    if os.path.exists(pp):
        pg = np.asarray(np.load(pp, mmap_mode="r")[y0:y1, x0:x1], np.float32)
        pw = _pgauss(np.clip(pg * 3.0, 0, 1), 4 * sc)
        F *= np.clip(1.0 - 2.0 * pw, 0, 1)
    out = np.lib.format.open_memmap(os.path.join(wd, INNER_DETAIL_FILE), mode="w+",
                                    dtype=np.float16, shape=(Hf, Wf))
    out[:] = 0
    out[y0:y1, x0:x1] = F.astype(np.float16)
    out.flush()
    del out
    rr2 = r[::4, ::4]
    return {"box": [y0, y1, x0, x1], "sigmas_px": [round(s1, 2), round(s2, 2)],
            "ray_damp": INNER_DETAIL_RAY_DAMP,
            "sd_1.05_1.2R": round(float(F[::4, ::4][(rr2 > 1.05) & (rr2 < 1.2)].std()), 5)}


def _tangential_filter(wd, lum, r, cy, cx, R, disc, blur_deg=6.0, na=2880, outer_blur=None):
    """Tangential unsharp: subtract a rotational blur about the disc centre
    from the log luminance. Softer texture than MGN/FNRGF.

    IT IS BLIND TO TANGENTIAL STRUCTURE, BY CONSTRUCTION, and that is not a
    quirk of this implementation -- it is the documented property of the whole
    method. Druckmullerova's thesis, section 5.1, on exactly this filter:

        "since the filter averages only in the tangential direction (around the
        Sun), it is direction-dependent. Structures that are oriented radially,
        such as plumes, are enhanced the most, structures that are oriented
        tangentially, i.e. parallel with the edge of the Sun (such as tops of
        loops and helmet streamers), are not enhanced at all."

    and Druckmuller, Rusin & Minarovjech (2006) section 4.1 on the same thing:
    "it is blind to tangential structures".

    So a user who raises this layer and sees plumes sharpen while the tops of
    loops do not is seeing the method work as designed, not a bug here.

    THE THESIS IS HARSHER STILL, and it is worth knowing why the layer is kept
    small rather than trusted. A moving average has a sinc frequency response,
    so its amplification is not monotone in frequency -- some scales are
    enhanced and some attenuated -- and its phase spectrum runs over the whole
    of [0, 2pi), which means structures can be SHIFTED. The thesis concludes
    that images filtered this way "are not suitable for further scientific
    interpretation", and records that this filter once had people doubting
    correct magnetic-field models, because it hid the closed loops those models
    predicted: eclipse images with this or a similar filter applied did not
    show the reality, they were physically incorrect, and the models were
    correct.

    The layer stays because it gives a texture the others do not, and because
    every claim above is about what it FAILS to show rather than about it
    inventing something. It is a look, not a measurement, and the caller should
    treat it that way.

    ORIGIN. The thesis and Druckmuller et al. 2006 (Contrib. Astron. Obs.
    Skalnate Pleso 36, 131, sec. 4.1) trace this filter to an image editor's
    radial (spin) blur used on eclipse pictures. Its first publication is not
    in the literature folder, so no source is named for it.
    """
    from skimage.transform import warp_polar
    H, W = lum.shape
    L = np.log10(np.clip(lum, 1.0, None))
    rmax = int(np.hypot(max(cy, H - cy), max(cx, W - cx))) + 8
    # 0.23.9: THE BLUR IS PARTIAL -- the disc carries weight 0, so a pixel
    # just outside a limb that wobbles by a few pixels of radius is no longer
    # averaged with the disc fill on the same arc. That fill (the disc's
    # median) is what printed a bright ring at the mask edge: measured on the
    # reference set as the layer's mean in shells outside the mask, +0.155 at
    # 0-4 px and +0.058 at 4-8 px, against +0.001 and -0.018 with the disc
    # weighted out. Grain at 1.02-1.10 R halves with it (0.039 -> 0.018 rms).
    Wt = (~disc).astype(np.float32)
    P = warp_polar(L * Wt, center=(cy, cx), radius=rmax, output_shape=(na, rmax), order=1)
    V = warp_polar(Wt, center=(cy, cx), radius=rmax, output_shape=(na, rmax), order=1)
    del Wt
    sigma_bins = blur_deg / 360.0 * na
    # normalized convolution: out-of-frame and disc samples don't drag the blur down
    Pb = (ndimage.gaussian_filter1d(P, sigma_bins, axis=0, mode="wrap") /
          np.maximum(ndimage.gaussian_filter1d(V, sigma_bins, axis=0, mode="wrap"), 1e-3))
    theta = np.arctan2(np.arange(H, dtype=np.float32)[:, None] - cy,
                       np.arange(W, dtype=np.float32)[None, :] - cx)
    tidx = (theta % (2 * np.pi)) / (2 * np.pi) * na
    ridx = np.clip(r, 0, rmax - 1)
    blur = ndimage.map_coordinates(Pb, [tidx.ravel(), ridx.ravel()],
                                   order=1, mode="nearest").reshape(H, W)
    res = L - blur
    outer = r > R + 10
    s = 1.4826 * np.median(np.abs(res[outer] - np.median(res[outer]))) if outer.any() else 0.01
    # 0.23.9: the far field of this layer was 85% sub-3 px grain (0.10 rms
    # against 0.017 of structure beyond 4 R on the reference set). The
    # RESIDUAL goes through the same radius-growing blur FNRGF's input does --
    # after `s` is taken, so the layer's gain is what it always was. Blurring
    # the input instead moved `s` and doubled the layer's amplitude.
    if outer_blur is not None and float(outer_blur[0]) > 0.0:
        res = radial_scale_blur(res, r, R, float(outer_blur[0]),
                                outer_blur[1][0], outer_blur[1][1], valid=~disc)
    pel = 0.5 + 0.5 * np.tanh(res / (4.0 * max(s, 1e-4)))
    pel[disc] = 0.5
    np.save(os.path.join(wd, "tangential.npy"), pel.astype(np.float32))


def _earthshine(wd, r, cy, cx, R):
    """Glare-model-subtracted, heavily denoised lunar disc from the longest tiers."""
    H, W = r.shape
    p = os.path.join(wd, "long_lum.npy")
    if not os.path.exists(p):
        np.save(os.path.join(wd, "earth.npy"), np.full((H, W), 0.5, np.float32))
        return
    longL = np.load(p)
    Ll = _pgauss(np.log10(np.clip(longL, 1.0, None)), 6)
    # low-order Fourier glare model on rings inside the disc
    order, na = 3, 720
    ang = np.linspace(0, 2 * np.pi, na, endpoint=False)
    cols = [np.ones(na)]
    for m in range(1, order + 1):
        cols += [np.cos(m * ang), np.sin(m * ang)]
    Adm = np.stack(cols, axis=1)
    nr = int(R) - 8
    mu_g = np.zeros((nr, na), np.float32)
    sa, ca = np.sin(ang), np.cos(ang)
    for i in range(nr):
        ys = np.clip(cy + i * sa, 0, H - 1); xs = np.clip(cx + i * ca, 0, W - 1)
        v = ndimage.map_coordinates(Ll, [ys, xs], order=1)
        keep = np.ones(na, bool)
        for _ in range(2):
            coef, *_ = np.linalg.lstsq(Adm[keep], v[keep], rcond=None)
            res = v - Adm @ coef
            s = 1.4826 * np.median(np.abs(res[keep]))
            keep = np.abs(res) < 2.5 * max(s, 1e-6)
        mu_g[i] = Adm @ coef
    mu_g = _pgauss(mu_g, (4, 0))
    theta = np.arctan2(np.arange(H, dtype=np.float32)[:, None] - cy,
                       np.arange(W, dtype=np.float32)[None, :] - cx)
    tidx = (theta % (2 * np.pi)) / (2 * np.pi) * na
    ridx = np.clip(r, 0, nr - 1)
    model = ndimage.map_coordinates(mu_g, [ridx.ravel(), tidx.ravel()],
                                    order=1, mode="nearest").reshape(H, W)
    res = np.where(r < R - 12, Ll - model, 0).astype(np.float32)
    # denoise at coarse scale (earthshine features are large), then normalize
    b = res[: H // 8 * 8, : W // 8 * 8].reshape(H // 8, 8, W // 8, 8).mean(axis=(1, 3))
    b = _pgauss(b, 1.6)
    up = _fit(ndimage.zoom(b, 8, order=1), (H, W))
    innerm = r < R - 40
    s = up[innerm].std() if innerm.any() else 1.0
    E = 0.5 + 0.5 * np.tanh(up / (2.5 * max(s, 1e-6)))
    feather = np.clip(((R - 25) - r) / 25, 0, 1)
    np.save(os.path.join(wd, "earth.npy"),
            (E * feather + 0.5 * (1 - feather)).astype(np.float32))


DENOISE_PROFILES = {
    "off":    (0.0, 0.0, 0.0, 0.0),
    "fine":   (1.5, 1.0, 0.0, 0.0),
    "medium": (1.8, 1.5, 0.8, 0.0),
    "strong": (2.2, 1.8, 1.2, 0.6),
}


def prominence_detail(red_half, gate_half, floor_map=None):
    """Fine structure of the prominences, from the H-alpha tier's RED channel.

    WHY A SEPARATE LAYER, AND WHY NOT MGN.

    Prominence interiors came out flat in every corona layer, and both external
    test sets showed it. Two measured reasons, on the reference bracket's biggest
    prominence (225 deg, R/GB 16.4):

    1. MGN's NORMALISATION WINDOW CLIPS THEM. `hi` is the 99.95th percentile of
       the frame -- the right choice for a corona, where a few hot pixels must
       not set the range. But a prominence is brighter than that: 37% of this
       one sat hard-clipped at xn = 1.0 in the red channel and 21% in the merged
       luminance, with the unclipped remainder squeezed into the top 6% of the
       range. Whatever structure it had was gone before the multiscale filter
       ran. Giving the layer its OWN window, taken inside the gate, drops the
       clipping to 2%.

    2. MGN IS THE WRONG FILTER FOR A COMPACT BRIGHT FEATURE. Its purpose is to
       divide out the local standard deviation so faint structure at any
       brightness comes up equally -- which is exactly what flattens a
       prominence, whose interior variation IS its local sigma. A plain
       multiscale unsharp keeps it. Correlation of the resulting layer's fine
       structure with the red channel's own, which no normalisation can fake:

           MGN, frame window (what the corona layers do)        0.037
           MGN, gate window, fine scales                        0.420
           MGN, gate window, corona scales                      0.375
           plain multiscale unsharp, gate-scaled                0.940   <-- this

       For reference the existing layers score inner 0.317, MGN 0.274, merged
       HDR 0.262 on the same measure.

    THE RED CHANNEL, not luminance. An H-alpha prominence puts most of its
    signal in R, and luminance weights R at 0.2126: going to luminance costs
    more than half the structure before any filter sees it (1.000 -> 0.417),
    which is the single largest loss in the chain.

    Returns a 0..1 layer at the input's resolution, 0.5 where there is nothing.
    """
    L = np.log10(np.clip(np.asarray(red_half, np.float32), 1.0, None))
    acc = np.zeros_like(L)
    # octave spacing with decreasing weight, the usual unsharp ladder; the
    # finest scale carries most of it because prominence structure is fine
    for sig, gain in ((1.0, 1.0), (2.0, 0.7), (4.0, 0.5), (8.0, 0.35)):
        acc += gain * (L - _pgauss(L, sig))
    del L
    # Scale by the spread INSIDE the prominences, so the layer uses its range on
    # them rather than on whatever else the frame contains. Dilated, so the
    # scaling is not set by the few brightest cores alone.
    sel = ndimage.binary_dilation(np.asarray(gate_half, np.float32) > 0.05,
                                  iterations=6)
    if sel.sum() < 200:
        sel = np.ones_like(acc, bool)
    v = acc[sel]
    sd = 1.4826 * float(np.median(np.abs(v - np.median(v))))
    if not np.isfinite(sd) or sd <= 0:
        sd = float(np.std(acc)) or 1.0
    out = np.clip(0.5 + acc / (6.0 * sd), 0.0, 1.0)
    del acc
    return out.astype(np.float32)


def denoise_loglum(L, noise_map, ks=(1.5, 1.0, 0.0, 0.0), levels=4):
    """Multiscale soft-threshold denoise of log-luminance: differences of
    Gaussian blurs at 1, 2, 4 ... px, each band soft-thresholded (Donoho 1995,
    IEEE Trans. Inf. Theory 41, 613: sgn(d) * max(|d| - t, 0)).
    ks: per-scale-level threshold strengths (finest first; 0 = level untouched).
    noise_map: per-pixel sigma of L (photon model)."""
    rng = np.random.default_rng(12345)
    probe = rng.standard_normal((512, 512)).astype(np.float32)
    sigmas = [1.0 * 2 ** i for i in range(levels)]
    # per-level response of unit white noise
    resp = []
    gp_prev = probe
    for s in sigmas:
        gp = _pgauss(probe, s)
        resp.append(float(np.std(gp_prev - gp)))
        gp_prev = gp
    g_prev = L
    details = []
    for s in sigmas:
        g = _pgauss(L, s)
        details.append(g_prev - g)
        g_prev = g
    base = g_prev
    rec = base
    for lvl, (d, rsp) in enumerate(zip(details, resp)):
        klvl = ks[lvl] if lvl < len(ks) else 0.0
        if klvl > 0:
            thr = klvl * rsp * noise_map
            d = np.sign(d) * np.maximum(np.abs(d) - thr, 0)
        rec = rec + d
    return rec


# THE FILAMENT DETAIL LAYER (0.25.1, 2026-10-10)
#
# Measured against a full-resolution reference render of the reference frames
# (2026-10-10): from 2 R out its filaments
# (structures 12-50 px wide) carry 2-2.5x our contrast while our grain (3-12 px)
# is up to 2x theirs. Our layers boost every fine scale about equally at every
# radius; the partial-convolution masks are unsharp masks, high-pass, so each
# of them carries the grain too, and FNRGF (order 30) is ten times too coarse
# for filaments. An adaptive per-band gain gives each band the gain that brings
# it to a target contrast, capped by that band's own noise.
#
# This layer does the same on the log luminance of the clean corona (stars
# lifted, prominences taken out): difference-of-Gaussian bands at
# BAND_SIGMAS px (scaled with R), the band's local rms over 4 sigma, its signal
# part sqrt(rms^2 - noise^2) with the noise from merge_noise.npy (the merge's
# own photon noise) times the band's white-noise factor; gain = target /
# signal, clipped to [BAND_GMIN, gmax]; capped so the noise it adds stays
# within BAND_BUDGET; nothing where the band is below the noise (gate on
# signal/noise 0.5..2; the finest band by the next band's); smoothed over 2 sigma. The two coarse bands ramp in
# from 1.3 to 1.9 R so they do not lift blotches next to the limb.
# Result on the reference set: filaments 0.8-1.4x the reference render's contrast at
# 1.8-3 R, grain at or below its (with partial convolution at 0.15).
# Rendered as rgb x exp(bandDetail x layer), composite view, like Inner detail.
BAND_DETAIL_FILE = "band_detail.npy"
BAND_SIGMAS = (1.5, 3.0, 6.0, 12.0, 24.0)        # px at R = 617
BAND_TARGETS = (0.050, 0.040, 0.024, 0.022, 0.024)
# THE FINE-ONLY FILAMENT LAYER (2026-10-12, "Experimental M4/M5"): the same
# bands, gains, noise caps and gates, with the three coarse targets cut to a
# third. Built in the same pass into band_detail_fine.npy; the render blends
# the two with "Filament detail: coarse part" (1 = band_detail as before,
# 0 = fine only). On the reference set it keeps the filaments and takes most
# of the blotchy 6-24 px texture next to the limb out (judged by eye, inner
# corona 2x and 1:1).
BAND_TARGETS_FINE = (0.050, 0.040, 0.008, 0.007, 0.008)
BAND_FINE_FILE = "band_detail_fine.npy"
BAND_GMAX = (6.0, 8.0, 10.0, 16.0, 16.0)
BAND_BUDGET = (0.006, 0.005, 0.004, 0.006, 0.006)
# THE NOISE IS NOT WHITE: demosaic and the sub-pixel shifts correlate it, so a
# white-noise factor puts 1.6x too much noise into the finest band (which then
# never got any gain) and 1.5x too little into the coarser ones. Each band's
# noise factor is measured on the stack instead: the 5th percentile, over
# 64 px tiles at 1.3-5.5 R, of the band's MAD over the merge's own noise
# (reference set: 0.59 / 0.17 / 0.093 / 0.047 / 0.023 against white 0.95 / 0.13
# / 0.062 / 0.031 / 0.016). Signal only adds to a tile, so the low tail is
# the noise. The finest band's own signal/noise is at the noise even at the
# limb; it is gated by the next band's instead (structure there = edges).
BAND_NOISE_TILE = 64
# FAR FIELD (2026-10-10, from testing: "all that is less bright is ugly blotchy"). Out
# where the corona is faint the 6-24 px bands also carry isotropic blotches
# (sky and merge residue a few times the photon noise) that the noise cap
# lets through. Filaments there are radial, the blotches are not: past
# BAND_FAR_R the gain of the bands >= 6 px is weighted by how radial the
# band's own structure is (structure tensor: tangential over radial gradient
# energy), and their target falls as (r/2)^-BAND_FAR_FALL as in the reference render.
BAND_FAR_R = (1.5, 2.2)          # the radial weighting eases in over this
BAND_ANISO = (0.15, 0.6)         # radial-ness: no gain below, full above
BAND_FAR_FALL = 0.75
BAND_GMIN = 0.6
BAND_COARSE_RAMP = (3, 1.3, 1.9, 0.3)              # bands >= 3: target x (0.3 at 1.3 R .. 1 at 1.9 R)


#: No detail band below this sigma (px): the stacks resolve ~1.4 px, and a
#: band narrower than that is demosaic texture and resampling noise.
SIGMA_FLOOR_PX = 1.2


def _band_white_factors(sigmas):
    rng = np.random.default_rng(0)
    w = rng.standard_normal((512, 512)).astype(np.float32)
    g = [w] + [_pgauss(w, s) for s in sigmas]
    return [float((g[i] - g[i + 1])[48:-48, 48:-48].std()) for i in range(len(sigmas))]


BAND_PROFILE_SIGMA_PX = 4.0   # smoothing of the radial profile past the rim (see build_band_detail)
BAND_PROFILE_RIM_PX = 6.0    # ... over this far past the rim edge, ramped in over as far again


PROFILE_SECTORS = 72            # azimuth sectors of sector_balanced_profile
PROFILE_SECTOR_COVER = 0.6      # a sector counts as in the frame above this share of its ring
PROFILE_OFFSET_TAU_R = 0.05     # its offset from the mean is a running mean over this far (R)


def sector_balanced_profile(rb, vv, val, cy, cx, sm, cnt, rho0, R,
                            ns=PROFILE_SECTORS, cover=PROFILE_SECTOR_COVER,
                            tau_R=PROFILE_OFFSET_TAU_R):
    """Per-radius sums of `val` (as `sm`, with the counts `cnt`) whose ratio
    stays the mean of the whole ring after part of the ring has left the
    frame. rb: the radius bin of every pixel; vv: the pixels used; rho0: the
    radius in px of bin 0 (for each sector's full count). Where every sector
    is covered the returned sums are `sm` unchanged."""
    H, W = rb.shape
    nb = sm.size
    ys = np.arange(H, dtype=np.float32)[:, None] - np.float32(cy)
    xs = np.arange(W, dtype=np.float32)[None, :] - np.float32(cx)
    sec = ((np.arctan2(ys, xs) + np.float32(np.pi)) * np.float32(ns / (2.0 * np.pi))).astype(np.int32)
    del ys, xs
    np.clip(sec, 0, ns - 1, out=sec)
    idx = (sec * nb + rb)[vv]
    del sec
    A_c = np.bincount(idx, minlength=ns * nb).reshape(ns, nb).astype(np.float64)
    A_s = np.bincount(idx, weights=val[vv].astype(np.float64), minlength=ns * nb).reshape(ns, nb)
    del idx
    rho = np.maximum(rho0 + np.arange(nb, dtype=np.float64) + 0.5, 1.0)
    full = 2.0 * np.pi * rho / ns
    pres = A_c >= cover * full[None, :]
    Ps = A_s / np.maximum(A_c, 1.0)
    P = sm / np.maximum(cnt, 1e-9)
    out = np.asarray(sm, np.float64).copy()
    a = 1.0 / max(tau_R * float(R), 1.0)
    d = np.zeros(ns)
    seen = np.zeros(ns, bool)
    last = None
    for j in range(nb):
        p = pres[:, j]
        if p.all():
            dj = Ps[:, j] - P[j]
            d = np.where(seen, d + a * (dj - d), dj)
            seen[:] = True
            last = float(P[j])
            continue
        if not seen.any() or cnt[j] <= 0:
            continue                    # never seen whole: nothing to hold
        if not p.any():
            p = A_c[:, j] >= 0.15 * full[j]     # only slivers left: use them
        if p.any():
            pj = float(np.mean(Ps[p, j] - d[p]))
            d[p] = d[p] + a * ((Ps[p, j] - pj) - d[p])
        elif last is not None:
            pj = last
        else:
            continue
        last = pj
        out[j] = pj * cnt[j]
    return out


def build_band_detail(wd, geo, progress=None, win=4.0, ease=None, r_out=6.0):
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    from . import promlayer as _plm
    lp = os.path.join(wd, _plm.CORONA_LUM)
    if not os.path.exists(lp):
        lp = merge_lum_path(wd)
    lum_m = np.load(lp, mmap_mode="r")
    H, W = lum_m.shape
    nzp = os.path.join(wd, "merge_noise.npy")
    if not os.path.exists(nzp):
        raise RuntimeError("no merge_noise.npy (re-stack needed)")
    sc = R / 617.0
    # resolution floor (audit D3), and each band at least an octave above
    # the previous one so no two bands collapse onto the same scale
    sig = []
    for s_ in BAND_SIGMAS:
        s_ = max(s_ * sc, SIGMA_FLOOR_PX)
        if sig and s_ < 1.6 * sig[-1]:
            s_ = 1.6 * sig[-1]
        sig.append(float(s_))
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx) / np.float32(R)
    del yy, xx
    prof = geo.get("limb_prof")
    if prof:
        Rm = limb_radius_map(np.asarray(prof, np.float32), (H, W), cy, cx,
                             float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))) / R
    else:
        Rm = np.float32(float(geo.get("Rmask", R + 4.0)) / R)
    lum = np.asarray(lum_m, np.float32)
    _mg = float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))
    Rm, _pk = _rim_edge(lum, r, Rm, R, _mg)        # start past the rim peak (see _rim_edge)
    if progress is not None:
        progress.log(f"  filament detail: starts at the rim peak, {_pk:.1f} px outside the limb", None)
    v = ((r >= Rm) & np.isfinite(lum) & (lum > 0)).astype(np.float32)
    lY = (np.log(np.maximum(lum, 1e-6)) * v).astype(np.float32)
    del lum
    # THE LIMB-RELATIVE RADIAL PROFILE IS NOT FILAMENT DETAIL (2026-10-11,
    # build 3). The corona's brightness peaks a few px outside the limb (the
    # limb blur against the steep falloff) and the coarse bands answered that
    # ridge with a negative lobe all round the Moon: the layer's azimuthal
    # mean was -0.038 at 12-30 px on one test set and -0.049 at
    # 20-30 px on the reference set, larger than its own spread there -- a
    # dark collar just beyond a bright rim, i.e. a ring (seen in a test render).
    # The per-radius mean about the measured limb (sum/count, so the empty
    # bins inside the Moon do not pull it down) is banded alongside and its
    # bands are taken out of what the layer ADDS -- not out of the gain
    # estimate, which stays exactly as tuned (taking it out there too raised
    # the gains by ~35 % everywhere: the profile's curvature had been counted
    # as structure, and the look was set on that).
    # SAMPLED AT THE FRACTIONAL RADIUS, not looked up by the integer bin: a
    # 1-px staircase in radius has jagged contours on the pixel grid, and the
    # 1.5-6 px bands of it (gain 3-9 near the limb) printed a fine hatch
    # all along the limb in the first test of this.
    _rel = r * np.float32(R) - np.asarray(Rm, np.float32) * np.float32(R) + np.float32(16.0)
    _rmax = int(r_out * R) + 32
    _rb = np.clip(_rel.astype(np.int32), 0, _rmax)
    _vv = v > 0
    _cnt = np.bincount(_rb[_vv], minlength=_rmax + 1)
    _sm = np.bincount(_rb[_vv], weights=lY[_vv].astype(np.float64), minlength=_rmax + 1)
    # THE PROFILE PAST THE FRAME EDGE (2026-11-12, a test set framed
    # tight): once a ring about the Sun runs off the frame, the mean of what
    # is left is the mean of different sectors, and the corona is not the
    # same brightness all round -- the profile bent at the Sun's distance to
    # the nearest frame edge, and its bands, taken out of every band below,
    # printed a ring there all round the Moon (+0.017 then -0.006 in the
    # layer at 2.90-2.98 R, the edge at 2.93 R). Past that radius each sector
    # that has left the frame is carried on at its last offset from the
    # mean (sector_balanced_profile); where every sector is in the frame the
    # profile is exactly as before.
    _sm = sector_balanced_profile(_rb, _vv, lY, cy, cx, _sm, _cnt,
                                  float(R) * float(np.median(Rm)) - 16.0, R)
    _pr = (ndimage.uniform_filter1d(_sm.astype(np.float64), 3)
           / np.maximum(ndimage.uniform_filter1d(_cnt.astype(np.float64), 3), 1e-9))
    # FINE RINGS FROM THE PROFILE (2026-10-16, FITS test set): the profile's own
    # band is subtracted from every band below, so whatever 1-4 px wiggle the
    # binned profile carries (bin to bin, from the pixel lattice and the
    # streamers crossing the bins) went into the layer as rings round the
    # Moon, coherent all the way round, while the merge itself had none:
    # 3e-4 in the two finest bands at 1.15-1.4 R against 3e-5 in the data.
    # The corona's mean profile has no structure that fine except at the rim,
    # so past the first BAND_PROFILE_RIM_PX it is smoothed by
    # BAND_PROFILE_SIGMA_PX; at the rim it keeps the 3-bin profile, whose
    # curvature the bands there need.
    _prs = (ndimage.gaussian_filter1d(_sm.astype(np.float64), BAND_PROFILE_SIGMA_PX)
            / np.maximum(ndimage.gaussian_filter1d(_cnt.astype(np.float64), BAND_PROFILE_SIGMA_PX), 1e-9))
    _db = np.arange(_pr.size, dtype=np.float64) - 16.0           # px past the rim edge
    _bw = np.clip((_db - BAND_PROFILE_RIM_PX) / BAND_PROFILE_RIM_PX, 0.0, 1.0)
    _bw = _bw * _bw * (3.0 - 2.0 * _bw)
    _pr = (1.0 - _bw) * _pr + _bw * _prs
    del _prs, _db, _bw
    _xb = np.arange(_pr.size, dtype=np.float64) + 0.5            # bin centres
    lP = (np.interp(np.clip(_rel, 0, _rmax).ravel(), _xb, _pr).reshape(_rel.shape).astype(np.float32)
          * v).astype(np.float32)                                # the radial profile alone
    del _rel, _rb, _vv, _cnt, _sm, _pr, _xb
    nv = [None]

    def nc(a, s):
        if nv[0] is None or nv[0][0] != s:
            nv[0] = (s, np.maximum(_pgauss(v, s), 1e-3))
        return _pgauss(a * v, s) / nv[0][1]
    wf = _band_white_factors(sig)
    _T = BAND_NOISE_TILE
    _ht, _wt = H // _T, W // _T

    def _tiles(a):
        return a[:_ht * _T, :_wt * _T].reshape(_ht, _T, _wt, _T).transpose(0, 2, 1, 3).reshape(_ht, _wt, _T * _T)
    _rt = r[_T // 2::_T, _T // 2::_T][:_ht, :_wt]
    _vt = _tiles(v).min(axis=2) > 0.5
    _sel = _vt & (_rt > 1.3) & (_rt < 5.5)
    N = np.asarray(np.load(nzp, mmap_mode="r"), np.float32)
    N = np.where(np.isfinite(N), N, 1.0)
    F = np.zeros((H, W), np.float32)
    F2 = np.zeros((H, W), np.float32)      # fine-only targets (BAND_TARGETS_FINE)
    prev = lY
    prevP = lP
    med = []
    hold = None
    _ur = None
    for k, s in enumerate(sig):
        cur = nc(lY, s)
        b = (prev - cur) * v
        prev = cur
        curP = nc(lP, s)
        bP = (prevP - curP) * v          # the profile's own band (radially symmetric)
        prevP = curP
        if _sel.sum() >= 50:
            _mad = 1.4826 * np.median(np.abs(_tiles(b)[_sel]), axis=1)
            _nt = np.median(_tiles(N)[_sel], axis=1)
            wk = float(np.percentile(_mad / np.maximum(_nt, 1e-9), 5))
            if np.isfinite(wk) and wk > 0:
                wf[k] = wk
        nb = N * wf[k]
        c2 = _pgauss(b * b * v, win * s) / np.maximum(_pgauss(v, win * s), 1e-3)
        srms = np.sqrt(np.maximum(c2 - nb * nb, 0.0))
        del c2
        T = BAND_TARGETS[k]
        if BAND_FAR_FALL > 0:
            T = T * np.minimum(1.0, (np.maximum(r, 1e-3) / 2.0) ** -BAND_FAR_FALL)
        if k >= BAND_COARSE_RAMP[0]:
            a0, a1, fl = BAND_COARSE_RAMP[1:]
            t_ = np.clip((r - a0) / (a1 - a0), 0, 1)
            T = T * (fl + (1 - fl) * t_ * t_ * (3 - 2 * t_))
        gk = np.clip(T / np.maximum(srms, 1e-9), BAND_GMIN, BAND_GMAX[k])
        gk = np.minimum(gk, 1.0 + BAND_BUDGET[k] / np.maximum(nb, 1e-9))
        # the fine-only layer: same radial modifiers, its own target
        if BAND_TARGETS_FINE[k] != BAND_TARGETS[k]:
            T2 = T * np.float32(BAND_TARGETS_FINE[k] / BAND_TARGETS[k])
            gk2 = np.clip(T2 / np.maximum(srms, 1e-9), BAND_GMIN, BAND_GMAX[k])
            gk2 = np.minimum(gk2, 1.0 + BAND_BUDGET[k] / np.maximum(nb, 1e-9))
            del T2
        else:
            gk2 = None
        gate = np.clip((srms / np.maximum(nb, 1e-9) - 0.5) / 1.5, 0, 1)
        del srms, nb
        if k == 0:
            assert gk2 is None                # the finest bands are shared by both layers
            hold = (b - bP, gk)               # gated by the next band, below
            del bP
            continue
        rr4 = r[::8, ::8]
        if k == 1 and hold is not None:
            b0, g0 = hold
            g0 = _pgauss((1.0 + (g0 - 1.0) * gate).astype(np.float32), 2 * sig[0])
            F += ((g0 - 1.0) * b0).astype(np.float32)
            F2 += ((g0 - 1.0) * b0).astype(np.float32)
            med.append([round(float(np.median(g0[::8, ::8][(rr4 > a) & (rr4 < a + 0.2)])), 2) for a in (1.1, 1.4, 2.4)])
            del b0, g0
            hold = None
        if k >= 2:
            bs = _pgauss(b, 0.5 * s)
            gy_, gx_ = np.gradient(bs)
            del bs
            if _ur is None:
                _rr = np.maximum(r * np.float32(R), 1.0)
                _ur = ((np.arange(H, dtype=np.float32)[:, None] - cy) / _rr,
                       (np.arange(W, dtype=np.float32)[None, :] - cx) / _rr)
                del _rr
            uy, ux = _ur
            gr = gx_ * ux + gy_ * uy
            gt = -gx_ * uy + gy_ * ux
            del gy_, gx_
            Tt = _pgauss(gt * gt, 3 * s)
            Tr = _pgauss(gr * gr, 3 * s)
            del gt, gr
            an = (Tt - Tr) / (Tt + Tr + 1e-20)
            del Tt, Tr
            wa = np.clip((an - BAND_ANISO[0]) / (BAND_ANISO[1] - BAND_ANISO[0]), 0, 1)
            del an
            fr = np.clip((r - BAND_FAR_R[0]) / (BAND_FAR_R[1] - BAND_FAR_R[0]), 0, 1)
            fr = fr * fr * (3 - 2 * fr)
            gate = gate * (1.0 - fr + fr * wa)
            del wa, fr
        gk = 1.0 + (gk - 1.0) * gate
        if gk2 is not None:
            gk2 = 1.0 + (gk2 - 1.0) * gate
        del gate
        gk = _pgauss(gk.astype(np.float32), 2 * s)
        _bb = (b - bP).astype(np.float32)
        F += ((gk - 1.0) * _bb).astype(np.float32)
        if gk2 is None:
            F2 += ((gk - 1.0) * _bb).astype(np.float32)
        else:
            gk2 = _pgauss(gk2.astype(np.float32), 2 * s)
            F2 += ((gk2 - 1.0) * _bb).astype(np.float32)
            del gk2
        del bP, _bb
        med.append([round(float(np.median(gk[::8, ::8][(rr4 > a) & (rr4 < a + 0.2)])), 2) for a in (1.1, 1.4, 2.4)])
        del b, gk
    if progress is not None:
        progress.log("  filament detail: noise factor per band " + ", ".join(f"{w:.3f}" for w in wf)
                     + "; median gain at 1.1/1.4/2.4 R " + "; ".join(str(m) for m in med), None)
    del prev, cur, lY, N, lP, prevP, curP
    # THE FADE-IN AT THE LIMB (2026-10-11): was 3 px past the mask then a
    # 0.03 R ramp -- 14 px on one test set's Moon, 19 px on another's -- so
    # the layers' texture stopped 10-20 px short of the limb, the strip read
    # as a smooth pale band, and the inner layer's texture piled up at the
    # end of the ramp (2x the normal strength at 16-20 px): a collar with an
    # edge (one test set). Both layers remove the limb-relative radial profile
    # and exclude the disc by normalised convolution, so the ramp only has to
    # hide the last pixels of the edge: DETAIL_LIMB_PAD_PX, then
    # DETAIL_LIMB_EASE_PX.
    _ease = (float(ease) if ease is not None else DETAIL_LIMB_EASE_PX / R)
    ti = np.clip((r - Rm - DETAIL_LIMB_PAD_PX / R) / _ease, 0, 1)
    ti = ti * ti * (3 - 2 * ti)
    F *= ti * np.clip(r_out - r, 0, 1)
    F2 *= ti * np.clip(r_out - r, 0, 1)
    pp = os.path.join(wd, "prom.npy")
    if os.path.exists(pp):
        pg = np.asarray(np.load(pp, mmap_mode="r"), np.float32)
        _pf = np.clip(1.0 - 2.0 * _pgauss(np.clip(pg * 3.0, 0, 1), 4 * sc), 0, 1)
        F *= _pf
        F2 *= _pf
        del pg, _pf
    for _fn, _arr in ((BAND_DETAIL_FILE, F), (BAND_FINE_FILE, F2)):
        out = np.lib.format.open_memmap(os.path.join(wd, _fn), mode="w+",
                                        dtype=np.float16, shape=(H, W))
        out[:] = _arr.astype(np.float16)
        out.flush()
        del out
    del F2
    return {"sigmas_px": [round(s, 2) for s in sig], "noise_factors": [round(w, 4) for w in wf],
            "median_gain_1.1_1.4_2.4R": med,
            "abs_max": round(float(np.abs(F).max()), 4)}


# THE THREAD DETAIL LAYER (2026-11-25, lab; picture test on the 600 mm set,
# "D looks pretty impressive").
#
# The filament layer above judges "is there signal" in all directions at
# once: a band's local rms against its noise. A thread of a streamer is at
# the noise per pixel in the 3-12 px bands from about 1.3 R out, so those
# bands get little or no gain there -- yet the thread is in the stack: summed
# ALONG itself it stands several times above the noise (share of pixels above
# 3 x noise at 1.5-2.2 R on the test set: 0.6 % per pixel against 15 % along
# lines in the 3 px band, 11 % against 64 % in the 6 px band). Grain has no
# direction, a thread has one; nothing isotropic can tell them apart (every
# isotropic method tried raised structure and grain together).
#
# Per band (the filament layer's 3, 6 and 12 px bands):
#   * line averages in many directions, a Gaussian along the line and
#     nothing across it (the band is band-limited already), in Fourier space,
#     mask-aware (normalised by the same average of the mask);
#   * the noise of a line average from the merge's own noise map: the low
#     tail over 64 px tiles of the tile's MAD (least over the directions) over
#     the noise map, as the filament layer does for its bands;
#   * the direction at a pixel from the smoothed line energy, and the
#     coherent coefficient d = the line average in that direction;
#   * the gain rule of curvelet contrast enhancement (IEEE Trans. Image
#     Process. 12, 706, 2003, Eq. 10): nothing below c x noise, eased in up
#     to 2c, then (target / |d|)^p, nothing above the target, capped;
#   * the layer is (gain - 1) x d: ONLY the coherent part is added. The
#     grain is left exactly as it is -- this is not a smoothing along the
#     filaments (that was tried and rejected, LAYER_BUILD 29).
# Three tests keep what is not a thread out:
#   * the line energy of the neighbourhood must stand above what noise alone
#     gives (noise-only runs of the same filters: 99 % below 1.6-1.9);
#   * one direction must stand out (mean resultant length of the energy
#     over direction, Solar Physics 293:132, 2018): a point -- the residue of
#     a lifted star -- has none and would otherwise become a stroke;
#   * from 1.25-1.6 R outward the stroke must run parallel to its
#     neighbourhood (the 12 px band's direction over ~30 px): residue above
#     the photon noise, which the noise map does not know, made short strokes
#     in random directions far out.
# Two line lengths: the longer finds more (it averages more noise away) but
# straightens the curved loops near the limb, so it is blended in from
# 1.3 to 1.7 R only; where both exist, the one standing higher above its
# noise is taken.
# The 6 and 12 px bands are worked at half size (their structure is sampled
# well enough there; a quarter of the time). The 1.5 px band is left out:
# beyond the limb zone it is noise along lines too (2.7 % above 3 x noise
# against 0.6 % for noise alone) and it added 0.0003 rms.
# Measured on the test set, Clean Steel M4, 1.5-2.2 R, streamer structure /
# grain in display levels: 1.35 / 1.30 -> 2.10 / 1.53 in the fine band and
# 2.5 / 1.1 -> 3.6 / 1.3 in the next; Moon and mean brightness unchanged.
# Rendered as rgb x exp(THREAD_DETAIL_GAIN x threadDetail x layer).
THREAD_FILE = "thread_detail.npy"
THREAD_BANDS = (1, 2, 3)                 # of BAND_SIGMAS: 3, 6, 12 px at R = 617
THREAD_ALONG = (3.65, 2.65, 1.9)         # line sigma over the band's sigma: 11, 16, 23 px
THREAD_LONG = (9.3, 6.6, 3.8)            # the long lines: 28, 40, 46 px
THREAD_NT = (18, 12, 12)                 # directions (a half turn), short lines
THREAD_NT_LONG = (30, 24, 18)
THREAD_HALF = (False, True, True)        # band worked at half size
THREAD_C = (3.5, 3.0, 3.0)               # x noise below which nothing is lifted
THREAD_E0 = (2.3, 1.9, 2.1)              # line energy of the neighbourhood: gate from here over 0.8
THREAD_RBAR = (0.25, 0.5)                # one direction must stand out: gate over this range
THREAD_TARGET = 0.016                    # the amplitude a thread is lifted toward (log units)
THREAD_P = 0.7
THREAD_GMAX = 16.0
THREAD_PAR_R = (1.25, 1.6)               # the parallel test eases in over this (R)
THREAD_PAR_SIGMA_PX = 30.0               # neighbourhood of the parallel test (at R = 617)
THREAD_LONG_R = (1.3, 1.7)               # the long lines ease in over this (R)
THREAD_LIMB_PX = (12.0, 20.0)            # starts this far outside the rim edge, eased in over this (at R = 617)
THREAD_PAD = 128                         # zero margin so a line does not wrap round the frame
THREAD_PROFILE_OUT = True                # the limb-relative radial profile taken out of the bands (2026-11-25)
THREAD_BOX_R = (2.8, 6.0, 6.0)           # each band only within this distance of the Sun (R), faded out over the last 0.4 R:
                                         # the 3 px band holds nothing past ~2.4 R on the test set (0.0001 rms at 2.2-3 R) and is the
                                         # costly one (full size)


def _thread_ss(t):
    t = np.clip(t, 0, 1)
    return t * t * (3 - 2 * t)


def _thread_lines(b, v, Nn, sel, tile, sa, esig, nt):
    """Line averages of the band `b` (already times the mask `v`) in `nt`
    directions; returns the coherent coefficient d, its signal-to-noise x,
    the neighbourhood's line energy over the noise el, the direction as a
    doubled angle th, and the mean resultant length rb."""
    from scipy import fft as sfft
    from .parallel import workers as _nw
    nw = _nw(cap=8, gb_per_worker=0)
    H, W = b.shape
    Hp = sfft.next_fast_len(H + THREAD_PAD, real=True)
    Wp = sfft.next_fast_len(W + THREAD_PAD, real=True)
    Fb = sfft.rfft2(b, s=(Hp, Wp), workers=nw)
    Fv = sfft.rfft2(v, s=(Hp, Wp), workers=nw)
    fy = sfft.fftfreq(Hp).astype(np.float32)[:, None]
    fx = sfft.rfftfreq(Wp).astype(np.float32)[None, :]
    ht, wt = H // tile, W // tile

    def tiles(a):
        return a[:ht * tile, :wt * tile].reshape(ht, tile, wt, tile).transpose(0, 2, 1, 3).reshape(ht, wt, tile * tile)

    def line(j):
        th = np.pi * j / nt                       # line direction, from +x toward +y
        al = fy * np.float32(np.sin(th)) + fx * np.float32(np.cos(th))
        TF = np.exp(np.float32(-2 * np.pi ** 2 * sa * sa) * al * al)
        num = sfft.irfft2(Fb * TF, s=(Hp, Wp), workers=nw)[:H, :W]
        dn = sfft.irfft2(Fv * TF, s=(Hp, Wp), workers=nw)[:H, :W]
        c = (num / np.maximum(dn, 0.5) * (dn > 0.5)).astype(np.float32)
        return c, _pgauss(c * c, esig)

    Emax = np.zeros((H, W), np.float32)
    Emin = np.full((H, W), np.inf, np.float32)
    idx = np.zeros((H, W), np.uint8)
    Nt = np.median(tiles(Nn)[sel], axis=1)
    madj = np.empty((nt, int(sel.sum())), np.float32)
    for j in range(nt):
        c, e = line(j)
        idx[e > Emax] = j
        np.maximum(Emax, e, out=Emax)
        np.minimum(Emin, e, out=Emin)
        madj[j] = 1.4826 * np.median(np.abs(tiles(c)[sel]), axis=1)
        del c, e
    wfl = float(np.percentile(madj.min(axis=0) / np.maximum(Nt, 1e-9), 5))
    if not (np.isfinite(wfl) and wfl > 0):
        raise RuntimeError("no noise level for the line averages")
    d = np.zeros((H, W), np.float32); ws = np.zeros((H, W), np.float32)
    cc = np.zeros((H, W), np.float32); sn_ = np.zeros((H, W), np.float32); se = np.zeros((H, W), np.float32)
    for j in range(nt):
        c, e = line(j)
        w = (e / np.maximum(Emax, 1e-30)) ** 8
        d += w * c; ws += w
        e = e - Emin
        cc += e * np.float32(np.cos(2 * np.pi * j / nt)); sn_ += e * np.float32(np.sin(2 * np.pi * j / nt)); se += e
        del c, e, w
    d /= np.maximum(ws, 1e-9)
    rb = np.sqrt(cc * cc + sn_ * sn_) / np.maximum(se, 1e-30)
    thm = np.arctan2(sn_, cc).astype(np.float32)   # the mean direction (doubled angle), not quantised to the step
    del ws, cc, sn_, se, Emin, Fb, Fv
    sn = np.maximum(Nn * np.float32(wfl), 1e-9)
    x = np.abs(d) / sn
    el = np.sqrt(Emax) / sn
    return d, x, el, idx.astype(np.float32) * np.float32(2 * np.pi / nt), rb, wfl, thm


# THE DIRECTION MAP (2026-11-25, Statistics tab "How radial is your corona?").
# The same line analysis knows, wherever a thread stands above its noise,
# which way it runs. From the 6 and 12 px bands (half size, short lines):
# each pixel's mean direction (doubled angle, weighted by the layer's own
# gates times the line energy) averaged over about the 12 px band's line
# length; kept where that average is coherent (> THREAD_DIR_COH), at least
# THREAD_DIR_FRAC of the neighbourhood is significant, outside the limb's
# own bright rim (tangential, it would read as 90 deg) and in connected areas
# of at least (THREAD_DIR_MIN_R R)^2 (isolated patches far out were residue).
# Stored: the direction of the structure (radians from +x toward +y, the
# image's own axes; modulo pi), NaN where not measured, half size. The tilt
# from radial is taken in the Statistics tab about the Sun's centre.
# Published reference for what it shows: The Astrophysical Journal 895:123
# (2020): fine structure tilted 10 deg or more out to 3 R, radial by ~4 R.
THREAD_DIR_FILE = "thread_dir.npz"
THREAD_DIR_COH = 0.6
THREAD_DIR_FRAC = 0.3
THREAD_DIR_RIM_R = 0.05
THREAD_DIR_MIN_R = 0.15


def _thread_dir_save(wd, acc, vh, rh, cy, cx, R, geo, sig, sc):
    sm = 1.9 * sig[3] * 0.5
    C = _pgauss(acc[0], sm); S = _pgauss(acc[1], sm); Wt = _pgauss(acc[2], sm)
    coh = np.sqrt(C * C + S * S) / np.maximum(Wt, 1e-9)
    theta = 0.5 * np.arctan2(S, C)
    frac = _pgauss(acc[3], sm) / np.maximum(_pgauss(vh, sm), 1e-3)
    theta = theta.astype(np.float32)
    rim = float(geo.get("Rmask", R + 4.0)) + THREAD_DIR_RIM_R * R
    # away from the frame's edge (and any border no tier covers): a straight edge of the data reads
    # as structure along it -- tangential at the top and bottom of the frame (seen on the 2023 set)
    # (the Moon's disc counts as inside here: the limb is handled by the rim cut, not by this margin)
    inside = ndimage.minimum_filter(((vh > 0.5) | (rh * np.float32(R) < rim)).astype(np.uint8),
                                    size=int(2 * round(2 * sm)) + 1, mode="constant") > 0
    ok = (frac > THREAD_DIR_FRAC) & (coh > THREAD_DIR_COH) & inside & (rh * np.float32(R) > rim)
    lab, n = ndimage.label(ok)
    if n:
        sz = np.bincount(lab.ravel())
        keep = sz >= (THREAD_DIR_MIN_R * R / 2.0) ** 2
        keep[0] = False
        ok = keep[lab]
    theta[~ok] = np.nan
    np.savez_compressed(os.path.join(wd, THREAD_DIR_FILE), theta=theta.astype(np.float16),
                        scale=np.float32(2.0), cy=np.float32(cy), cx=np.float32(cx), R=np.float32(R))


def build_thread_detail(wd, geo, progress=None, r_out=6.0):
    cy, cx, R = float(geo["cy"]), float(geo["cx"]), float(geo["R"])
    from . import promlayer as _plm
    lp = os.path.join(wd, _plm.CORONA_LUM)
    if not os.path.exists(lp):
        lp = merge_lum_path(wd)
    lum_m = np.load(lp, mmap_mode="r")
    H, W = lum_m.shape
    nzp = os.path.join(wd, "merge_noise.npy")
    if not os.path.exists(nzp):
        raise RuntimeError("no merge_noise.npy (re-stack needed)")
    sc = R / 617.0
    sig = []
    for s_ in BAND_SIGMAS:                       # the filament layer's own bands
        s_ = max(s_ * sc, SIGMA_FLOOR_PX)
        if sig and s_ < 1.6 * sig[-1]:
            s_ = 1.6 * sig[-1]
        sig.append(float(s_))
    yy = np.arange(H, dtype=np.float32)[:, None] - cy
    xx = np.arange(W, dtype=np.float32)[None, :] - cx
    r = np.sqrt(yy * yy + xx * xx) / np.float32(R)
    del yy, xx
    prof = geo.get("limb_prof")
    if prof:
        Rm = limb_radius_map(np.asarray(prof, np.float32), (H, W), cy, cx,
                             float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))) / R
    else:
        Rm = np.float32(float(geo.get("Rmask", R + 4.0)) / R)
    lum = np.asarray(lum_m, np.float32)
    _mg = float(geo.get("limb_margin", geo.get("Rmask", R + 4.0) - R))
    Rm, _pk = _rim_edge(lum, r, Rm, R, _mg)
    v = ((r >= Rm) & np.isfinite(lum) & (lum > 0)).astype(np.float32)
    lY = (np.log(np.maximum(np.nan_to_num(lum, nan=1e-6), 1e-6)) * v).astype(np.float32)
    del lum
    # THE LIMB-RELATIVE RADIAL PROFILE TAKEN OUT (2026-11-25), as the filament
    # layer does (see build_band_detail): the steep fall of brightness from the
    # rim outward is the same all round the Moon, and in the bands it read as
    # structure running along the limb -- the direction map showed a solid ring
    # at 90 deg there and had to stop at 1.13 Sun radii. With the profile's own
    # bands subtracted, what is left near the limb is the loops and threads.
    lP = None
    if THREAD_PROFILE_OUT:
        _rel = r * np.float32(R) - np.asarray(Rm, np.float32) * np.float32(R) + np.float32(16.0)
        _rmax = int(r_out * R) + 32
        _rb = np.clip(_rel.astype(np.int32), 0, _rmax)
        _vv = v > 0
        _cnt = np.bincount(_rb[_vv], minlength=_rmax + 1)
        _sm = np.bincount(_rb[_vv], weights=lY[_vv].astype(np.float64), minlength=_rmax + 1)
        _sm = sector_balanced_profile(_rb, _vv, lY, cy, cx, _sm, _cnt,
                                      float(R) * float(np.median(Rm)) - 16.0, R)
        _pr = (ndimage.uniform_filter1d(_sm.astype(np.float64), 3)
               / np.maximum(ndimage.uniform_filter1d(_cnt.astype(np.float64), 3), 1e-9))
        _prs = (ndimage.gaussian_filter1d(_sm.astype(np.float64), BAND_PROFILE_SIGMA_PX)
                / np.maximum(ndimage.gaussian_filter1d(_cnt.astype(np.float64), BAND_PROFILE_SIGMA_PX), 1e-9))
        _db = np.arange(_pr.size, dtype=np.float64) - 16.0
        _bw = np.clip((_db - BAND_PROFILE_RIM_PX) / BAND_PROFILE_RIM_PX, 0.0, 1.0)
        _bw = _bw * _bw * (3.0 - 2.0 * _bw)
        _pr = (1.0 - _bw) * _pr + _bw * _prs
        _xb = np.arange(_pr.size, dtype=np.float64) + 0.5
        lP = (np.interp(np.clip(_rel, 0, _rmax).ravel(), _xb, _pr).reshape(_rel.shape).astype(np.float32)
              * v).astype(np.float32)
        del _rel, _rb, _vv, _cnt, _sm, _pr, _prs, _db, _bw, _xb
    N = np.asarray(np.load(nzp, mmap_mode="r"), np.float32)
    N = np.where(np.isfinite(N), N, 1.0).astype(np.float32)
    # the fade: in outside the rim edge, out toward r_out; the prominences kept out
    fade = (_thread_ss((r * np.float32(R) - np.asarray(Rm, np.float32) * np.float32(R) - THREAD_LIMB_PX[0] * sc)
                       / (THREAD_LIMB_PX[1] * sc)) * np.clip(r_out - r, 0, 1) * v).astype(np.float32)
    del Rm
    pp = os.path.join(wd, "prom.npy")
    if os.path.exists(pp):
        pg = np.asarray(np.load(pp, mmap_mode="r"), np.float32)
        fade *= np.clip(1.0 - 2.0 * _pgauss(np.clip(pg * 3.0, 0, 1), 4 * sc), 0, 1)
        del pg

    def half(a):
        return a[:H // 2 * 2, :W // 2 * 2].reshape(H // 2, 2, W // 2, 2).mean(axis=(1, 3)).astype(np.float32)

    # the bands, as the filament layer builds them
    kmax = max(THREAD_BANDS)
    bands = {}
    prev = lY
    prevP = lP
    for k in range(kmax + 1):
        den = np.maximum(_pgauss(v, sig[k]), 1e-3)
        cur = _pgauss(lY * v, sig[k]) / den
        curP = _pgauss(lP * v, sig[k]) / den if lP is not None else None
        if k in THREAD_BANDS:
            b = (prev - cur) if lP is None else ((prev - cur) - (prevP - curP))
            b = (b * v).astype(np.float32)
            bands[k] = half(b) if THREAD_HALF[THREAD_BANDS.index(k)] else b
            del b
        prev, prevP = cur, curP
        del den
    del prev, cur, prevP, curP, lY, lP
    res = {False: (v, N, r), True: (half(v), half(N), half(r))}
    res[True] = ((res[True][0] > 0.999).astype(np.float32), res[True][1], res[True][2])
    T = BAND_NOISE_TILE

    def tsel(vv, rr, t):
        ht, wt = vv.shape[0] // t, vv.shape[1] // t
        tv = vv[:ht * t, :wt * t].reshape(ht, t, wt, t).min(axis=(1, 3)) > 0.5
        rt = rr[t // 2::t, t // 2::t][:ht, :wt]
        s_ = tv & (rt > 1.3) & (rt < 3.1)
        if s_.sum() < 50:
            raise RuntimeError("too little corona between 1.3 and 3.1 R to measure the line noise")
        return s_

    def gains(d, x, el, th, rb, i, ref, rr):
        y = np.clip((THREAD_TARGET / np.maximum(np.abs(d), 1e-9)) ** THREAD_P, 1.0, THREAD_GMAX)
        ck = THREAD_C[i]
        w = (_thread_ss((x - ck) / ck) * _thread_ss((el - THREAD_E0[i]) / 0.8)
             * _thread_ss((rb - THREAD_RBAR[0]) / (THREAD_RBAR[1] - THREAD_RBAR[0])))
        rc, rs, coh = ref
        par = _thread_ss(((np.cos(th) * rc + np.sin(th) * rs) - 0.5) / 0.35) * _thread_ss((coh - 0.3) / 0.3)
        tp = _thread_ss((rr - THREAD_PAR_R[0]) / (THREAD_PAR_R[1] - THREAD_PAR_R[0]))
        return ((y - 1) * w * (1 - tp + tp * par) * d).astype(np.float32)

    def up(a):
        o = np.zeros((H, W), np.float32)
        o[:H // 2 * 2, :W // 2 * 2] = np.repeat(np.repeat(a, 2, axis=0), 2, axis=1)
        return o

    F = np.zeros((H, W), np.float32)
    ref_h = None
    info = {}
    _hq = res[True][0].shape
    dir_acc = [np.zeros(_hq, np.float32) for _ in range(4)]      # w cos, w sin, w, significant
    for k in sorted(THREAD_BANDS, reverse=True):          # coarsest first: it gives the neighbourhood's direction
        i = THREAD_BANDS.index(k)
        hf = THREAD_HALF[i]
        q = 0.5 if hf else 1.0
        vv, Nn, rr = res[hf]
        Hq, Wq = vv.shape
        # only the box round the Sun where this band can hold threads
        hb = int(THREAD_BOX_R[i] * R * q) + 8
        y0, y1 = max(0, int(cy * q) - hb), min(Hq, int(cy * q) + hb)
        x0, x1 = max(0, int(cx * q) - hb), min(Wq, int(cx * q) + hb)
        sl = (slice(y0, y1), slice(x0, x1))
        b = np.ascontiguousarray(bands.pop(k)[sl])
        vc, Nc, rc_ = vv[sl], Nn[sl], rr[sl]
        t = T // 2 if hf else T
        sel = tsel(vc, rc_, t)
        s = sig[k] * q
        if progress is not None:
            progress.log(f"  thread detail: band {sig[k]:.1f} px...", None)
        d, x, el, th, rb, wfl, thm = _thread_lines(b, vc, Nc, sel, t, THREAD_ALONG[i] * s, THREAD_ALONG[i] * s,
                                                    THREAD_NT[i])
        if hf:
            # the direction map for the Statistics tab (see THREAD_DIR_FILE)
            wd_ = (_thread_ss((x - THREAD_C[i]) / THREAD_C[i]) * _thread_ss((el - THREAD_E0[i]) / 0.8)
                   * _thread_ss((rb - THREAD_RBAR[0]) / (THREAD_RBAR[1] - THREAD_RBAR[0]))
                   * np.minimum(el * el, 100.0)).astype(np.float32)
            dir_acc[0][sl] += wd_ * np.cos(thm)
            dir_acc[1][sl] += wd_ * np.sin(thm)
            dir_acc[2][sl] += wd_
            np.maximum(dir_acc[3][sl], (wd_ > 0.5).astype(np.float32), out=dir_acc[3][sl])
            del wd_
        del thm
        if ref_h is None:
            if not hf or (y0, y1, x0, x1) != (0, Hq, 0, Wq) and THREAD_BOX_R[i] < r_out:
                raise RuntimeError("the coarsest thread band must be a half-size band over the whole frame")
            w3 = np.minimum(np.maximum(el * el - 1.0, 0.0), 400.0)
            sp = THREAD_PAR_SIGMA_PX * sc * q
            rc = _pgauss(w3 * np.cos(th), sp); rs = _pgauss(w3 * np.sin(th), sp); rn = np.maximum(_pgauss(w3, sp), 1e-6)
            nrm = np.sqrt(rc * rc + rs * rs)
            ref_h = (np.zeros((Hq, Wq), np.float32), np.zeros((Hq, Wq), np.float32), np.zeros((Hq, Wq), np.float32))
            ref_h[0][sl] = rc / np.maximum(nrm, 1e-9); ref_h[1][sl] = rs / np.maximum(nrm, 1e-9); ref_h[2][sl] = nrm / rn
            del w3, rc, rs, rn, nrm
        if hf:
            ref = tuple(a[sl] for a in ref_h)
        else:
            ref = tuple(np.ascontiguousarray(up(a)[sl]) for a in ref_h)
        Fs = gains(d, x, el, th, rb, i, ref, rc_)
        dl, xl, ell, thl, _rbl, wfll, _thml = _thread_lines(b, vc, Nc, sel, t, THREAD_LONG[i] * s,
                                                            0.6 * THREAD_LONG[i] * s, THREAD_NT_LONG[i])
        del b, _rbl, _thml
        pick = xl > x
        Fl = gains(np.where(pick, dl, d), np.where(pick, xl, x), np.where(pick, ell, el), np.where(pick, thl, th),
                   rb, i, ref, rc_)
        del d, x, el, th, rb, dl, xl, ell, thl, pick, ref
        tl = _thread_ss((rc_ - THREAD_LONG_R[0]) / (THREAD_LONG_R[1] - THREAD_LONG_R[0]))
        Fk = ((1 - tl) * Fs + tl * Fl) * _thread_ss((THREAD_BOX_R[i] - rc_) / 0.4)
        del Fs, Fl, tl
        Fq = np.zeros((Hq, Wq), np.float32)
        Fq[sl] = Fk
        del Fk
        if hf:                                           # back to full size, linear
            Fq = ndimage.zoom(Fq, 2, order=1, mode="nearest", grid_mode=True)
            o = np.zeros((H, W), np.float32)
            o[:Fq.shape[0], :Fq.shape[1]] = Fq[:H, :W]
            Fq = o
        F += Fq
        del Fq
        info[f"{sig[k]:.1f}"] = [round(wfl, 4), round(wfll, 4)]
    try:
        _thread_dir_save(wd, dir_acc, res[True][0], res[True][2], cy, cx, R, geo, sig, sc)
    except Exception as _e:
        _rm_quiet(os.path.join(wd, THREAD_DIR_FILE))
        if progress is not None:
            progress.log(f"[warn] thread detail: direction map not saved ({_e})", None)
    del dir_acc
    F *= fade
    rr4 = r[::8, ::8]
    rms = [round(float(F[::8, ::8][(rr4 > a) & (rr4 < b_)].std()), 4) for a, b_ in ((1.1, 1.3), (1.5, 2.2), (2.2, 3.0))]
    if progress is not None:
        progress.log("  thread detail: line noise over the noise map per band (short, long) "
                     + ", ".join(f"{k_} px {v_[0]:.3f}/{v_[1]:.3f}" for k_, v_ in info.items())
                     + f"; layer rms at 1.1-1.3 / 1.5-2.2 / 2.2-3.0 R {rms[0]} / {rms[1]} / {rms[2]}", None)
    out = np.lib.format.open_memmap(os.path.join(wd, THREAD_FILE), mode="w+", dtype=np.float16, shape=(H, W))
    out[:] = F.astype(np.float16)
    out.flush()
    del out
    return {"line_noise": info, "rms_1.2_1.85_2.6R": rms, "abs_max": round(float(np.abs(F).max()), 4)}
