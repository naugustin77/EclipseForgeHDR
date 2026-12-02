"""Names used before 0.34.0 for some settings, layer files and stored values.

Work folders, saved settings and the .params.json sidecars written by older
versions still carry them. They are translated here, in one place, so the rest
of the code uses only the current names: the partial-convolution layer
("pconv"), the tangential filter ("tangential") and the linear-fit photometry
("linfit").
"""
import json
import os

# layer files in a work folder: old -> current
_FILES = {
    "hill.npy": "pconv.npy",
    "hill_log.npy": "pconv_log.npy",
    "hill_sigma.npy": "pconv_sigma.npy",
    "pellett.npy": "tangential.npy",
}

# setting keys (sliders, looks, saved settings, export sidecars): old -> current
_KEYS = {
    "hillMix": "pconvMix", "hillLogK": "pconvLogK", "hillGain": "pconvGain",
    "hillDenoise": "pconvDenoise", "hillBase": "pconvBase",
    "hillZone": "pconvZone", "hillZoneR": "pconvZoneR",
    "hill0": "pconv0", "hill1": "pconv1", "hill2": "pconv2",
    "hill3": "pconv3", "hill4": "pconv4",
}

# entries of report.json: old -> current
_REPORT = {"hill": "pconv", "hill_chain": "linfit_chain"}
_OLD_PHOT = "hill"


def migrate_keys(d):
    """A settings dict with old keys under their current names. A current key
    already present wins over its old form."""
    if not isinstance(d, dict):
        return d
    out = {}
    for k, v in d.items():
        n = _KEYS.get(k, k)
        if n != k and n in d:
            continue
        out[n] = v
    return out


def old_key(k):
    """The pre-0.34.0 name of a current setting key, or None."""
    for o, n in _KEYS.items():
        if n == k:
            return o
    return None


def migrate_workdir(wd):
    """Rename an older work folder's layer files and report entries in place,
    so it is reused as it is (no re-stack, no rebuilt layers). Cheap when there
    is nothing to do: a few existence checks."""
    try:
        found = [o for o in _FILES if os.path.exists(os.path.join(wd, o))]
        if not found:
            return
        for o in found:
            n = os.path.join(wd, _FILES[o])
            if not os.path.exists(n):
                os.replace(os.path.join(wd, o), n)
        rp = os.path.join(wd, "report.json")
        if os.path.exists(rp):
            r = json.load(open(rp, encoding="utf-8"))
            ch = False
            for o, n in _REPORT.items():
                if o in r and n not in r:
                    r[n] = r.pop(o)
                    ch = True
            if r.get("photometry_mode") == _OLD_PHOT:
                r["photometry_mode"] = "linfit"
                ch = True
            if ch:
                tmp = rp + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(r, f, indent=1)
                os.replace(tmp, rp)
    except Exception:
        pass
