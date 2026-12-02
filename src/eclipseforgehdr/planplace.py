"""A PLACE FROM TYPED COORDINATES OR A MAP LINK (Plan tab; lab, 2026-11-29).

The Plan tab takes a place by a click on its map. This module reads a place
from text instead: coordinates as people write them, or a link copied from a
web map.

COORDINATES (parse_coordinates). Latitude first, longitude second, unless
the letters N, S, E, W say otherwise:
    21.4858, 39.1925          21.4858 39.1925         -33.86; 151.21
    21.4858 N 39.1925 E       N 21.4858, E 39.1925    39.1925E 21.4858N
    21°29'08.9"N 39°11'33.0"E          21 29 8.9 N 39 11 33 E
    21° 29.148' N, 39° 11.55' E        21,4858 39,1925   (decimal commas)
Without letters a text of two, four or six numbers is split in the middle
(or at its one comma or semicolon). Anything else is not read: a place is
not guessed from numbers that do not fit.

LINKS (parse_link). The link forms of the common web maps hold the place in
the address itself, and it is read from there without a connection:
    .../@21.4858,39.1925,12z         the map's centre
    ...!3d21.4858!4d39.1925          a marked place (taken before the centre)
    ?q=21.4858,39.1925   ?ll=   ?query=   ?destination=   ?center=   ?sll=
    /search/21.4858,+39.1925    /place/21.4858,39.1925
    #map=12/21.4858/39.1925     ?mlat=21.4858&mlon=39.1925
    ?cp=21.4858~39.1925         geo:21.4858,39.1925
A name in the link (/place/Some+Name/) comes back with the place, as a
suggestion for the name it is saved under.

SHORT LINKS (resolve). A short share link holds no place, only a forward to
the long one. For the hosts in SHORT_HOSTS the forward is asked for on the
web, nothing else: the answer's address is read, the page is not loaded, and
a forward is followed only while it stays with that service's own hosts.
Some share links lead to an address with a name and no coordinates; then the
place cannot be read and the caller is told so.

Returns everywhere: dict(lat, lon, name, how) or None; lon in -180..180.
"""
import re
import urllib.error
import urllib.parse
import urllib.request

SHORT_HOSTS = ("maps.app.goo.gl", "goo.gl", "g.co")
FORWARD_HOSTS = ("goo.gl", "g.co")                    # and the map service's own hosts, see _forward_host
MAX_FORWARDS = 4
TIMEOUT_S = 6.0

_NUM = r"[-+]?\d+(?:\.\d+)?"
_PAIR = re.compile(r"^\s*(?:loc:)?\s*(%s)\s*[, ]\s*\+?(%s)\s*$" % (_NUM, _NUM))


def _ok(lat, lon):
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 360.0


def _out(lat, lon, how, name=""):
    lat, lon = float(lat), float(lon)
    if not _ok(lat, lon):
        return None
    return dict(lat=round(lat, 6), lon=round((lon + 180.0) % 360.0 - 180.0, 6), name=str(name or "").strip()[:60], how=how)


def _pair(s):
    m = _PAIR.match(s or "")
    return (float(m.group(1)), float(m.group(2))) if m else None


def parse_coordinates(text):
    """Coordinates typed or pasted as text (see the module's head); None when
    the text is not a pair of coordinates."""
    t = str(text or "").strip()
    if not t or len(t) > 120:
        return None
    # decimal commas: two numbers, each with a comma, apart by a blank or a semicolon
    m = re.match(r"^\s*([-+]?\d+),(\d+)\s*[; ]\s*([-+]?\d+),(\d+)\s*$", t)
    if m:
        t = "%s.%s %s.%s" % m.groups()
    t = t.upper().replace("−", "-")
    t = re.sub(r"\b(LATITUDE|LONGITUDE|LAT|LONG|LON|LNG)\b\s*[:=]?", " ", t)
    # degree, minute and second signs (also the typographic ones) are separators
    t = re.sub(r"[°º′″’”'\"]", " ", t)
    if re.search(r"[^0-9NSEW+\-.,; \t]", t):
        return None
    toks = re.findall(r"%s|[NSEW]|[,;]" % _NUM, t)
    letters = [k for k in toks if k in "NSEW"]
    groups = []                              # [numbers, letter or None]
    if letters:
        if len(letters) != 2:
            return None
        prefix = toks[0] in "NSEW"
        cur = None
        for k in toks:
            if k in ",;":
                continue
            if k in "NSEW":
                if prefix:
                    cur = [[], k]
                    groups.append(cur)
                elif cur is None:
                    return None
                else:
                    cur[1] = k
                    cur = None
            else:
                if cur is None:
                    if prefix:
                        return None
                    cur = [[], None]
                    groups.append(cur)
                cur[0].append(k)
        if len(groups) != 2 or any(g[1] is None for g in groups):
            return None
    else:
        nums = [k for k in toks if k not in ",;"]
        seps = [i for i, k in enumerate(toks) if k in ",;"]
        if len(seps) == 1:
            n_before = len([k for k in toks[:seps[0]] if k not in ",;"])
            groups = [[nums[:n_before], None], [nums[n_before:], None]]
        elif not seps and len(nums) in (2, 4, 6):
            groups = [[nums[:len(nums) // 2], None], [nums[len(nums) // 2:], None]]
        else:
            return None
    vals = []
    for nums, letter in groups:
        if not 1 <= len(nums) <= 3:
            return None
        v = [float(k) for k in nums]
        if any(x < 0 or x >= 60 for x in v[1:]) or (len(v) > 1 and abs(v[0]) != int(abs(v[0]))):
            return None
        neg = nums[0].startswith("-")
        a = abs(v[0]) + (v[1] / 60.0 if len(v) > 1 else 0.0) + (v[2] / 3600.0 if len(v) > 2 else 0.0)
        if letter:
            if neg:
                return None                  # a sign and a letter: which one counts?
            a = -a if letter in "SW" else a
        elif neg:
            a = -a
        vals.append((a, letter))
    (a, la), (b, lb) = vals
    if la and lb:
        if (la in "NS") == (lb in "NS"):
            return None
        lat, lon = (a, b) if la in "NS" else (b, a)
    else:
        lat, lon = a, b
    if abs(lat) > 90.0 or abs(lon) > 180.0:
        return None
    return _out(lat, lon, "coordinates")


def _link_name(path):
    m = re.search(r"/place/([^/@]+)", path)
    if not m:
        return ""
    nm = urllib.parse.unquote_plus(m.group(1)).strip()
    return "" if _pair(nm) or parse_coordinates(nm) else nm


def looks_like_link(text):
    t = str(text or "").strip().lower()
    return t.startswith(("http://", "https://", "geo:")) or bool(re.match(r"^[a-z0-9.-]+\.[a-z]{2,}/", t))


def parse_link(text):
    """The place a map link's address holds; None when it holds none."""
    t = str(text or "").strip()
    if not t or len(t) > 2000:
        return None
    if t.lower().startswith("geo:"):
        p = _pair(t[4:].split("?")[0].split(";")[0])
        return _out(p[0], p[1], "link") if p else None
    if "://" not in t:
        t = "https://" + t
    try:
        u = urllib.parse.urlsplit(t)
    except ValueError:
        return None
    path = urllib.parse.unquote(u.path)
    whole = urllib.parse.unquote(t)
    name = _link_name(u.path)
    # a marked place, then the query, then the path, then the map's centre
    m = re.search(r"!3d(%s)!4d(%s)" % (_NUM, _NUM), whole)
    if m:
        return _out(m.group(1), m.group(2), "link", name)
    q = urllib.parse.parse_qs(u.query)
    if "mlat" in q and "mlon" in q:
        try:
            return _out(float(q["mlat"][0]), float(q["mlon"][0]), "link", name)
        except ValueError:
            pass
    for key in ("q", "query", "ll", "coordinate", "destination", "daddr", "center", "sll", "saddr"):
        for val in q.get(key, []):
            p = _pair(val)
            if p:
                return _out(p[0], p[1], "link", name)
    for val in q.get("cp", []):
        p = _pair(val.replace("~", ","))
        if p:
            return _out(p[0], p[1], "link", name)
    m = re.search(r"/(?:search|place|dir)/(?:[^/]*/)*?(%s),\s*\+?(%s)(?:/|$)" % (_NUM, _NUM), path.replace("+", " "))
    if m:
        return _out(m.group(1), m.group(2), "link", name)
    m = re.search(r"/@(%s),(%s)" % (_NUM, _NUM), path)
    if m:
        return _out(m.group(1), m.group(2), "link", name)
    m = re.match(r"^map=\d+(?:\.\d+)?/(%s)/(%s)" % (_NUM, _NUM), u.fragment or "")
    if m:
        return _out(m.group(1), m.group(2), "link", name)
    return None


def _host_in(host, hosts):
    host = (host or "").lower().split(":")[0]
    return any(host == h or host.endswith("." + h) for h in hosts)


def _forward_host(host):
    host = (host or "").lower()
    return _host_in(host, FORWARD_HOSTS) or bool(re.search(r"(^|\.)google\.[a-z]{2,3}(\.[a-z]{2})?$", host))


def is_short_link(text):
    t = str(text or "").strip()
    if "://" not in t:
        t = "https://" + t
    try:
        return _host_in(urllib.parse.urlsplit(t).hostname, SHORT_HOSTS)
    except ValueError:
        return False


class _NoForward(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _forward_of(url):
    """Where an address forwards to (the answer's Location), or None. The
    page itself is not read."""
    op = urllib.request.build_opener(_NoForward)
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Mozilla/5.0"})
    try:
        r = op.open(req, timeout=TIMEOUT_S)
        r.close()
        return None
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        return urllib.parse.urljoin(url, loc) if loc else None


def resolve(text, forward_of=None):
    """A short share link followed to the address it stands for.
    Returns (place or None, the last address reached, error text or None)."""
    forward_of = forward_of or _forward_of
    url = str(text or "").strip()
    if "://" not in url:
        url = "https://" + url
    if not is_short_link(url):
        return None, url, "not a short link"
    for _ in range(MAX_FORWARDS):
        try:
            nxt = forward_of(url)
        except Exception as e:
            return None, url, "the link could not be looked up (%s)" % (getattr(e, "reason", None) or type(e).__name__)
        if not nxt:
            break
        u = urllib.parse.urlsplit(nxt)
        if u.scheme != "https" or not _forward_host(u.hostname):
            return None, url, "the link leads somewhere else"
        # a consent page in between carries the address it was asked for
        cont = urllib.parse.parse_qs(u.query).get("continue", [])
        if (u.hostname or "").startswith("consent.") and cont:
            nxt = cont[0]
        url = nxt
        p = parse_link(url)
        if p:
            return p, url, None
    return None, url, "the link holds a name but no coordinates"


def parse(text, online=True, forward_of=None):
    """Text from the Plan tab's field -> dict(ok, lat, lon, name, how) or
    dict(ok=False, error)."""
    t = str(text or "").strip()
    if not t:
        return dict(ok=False, error="nothing typed")
    p = parse_coordinates(t)
    if p is None and looks_like_link(t):
        p = parse_link(t)
        if p is None and is_short_link(t):
            if not online:
                return dict(ok=False, error="a short link has to be looked up on the web")
            p, _url, err = resolve(t, forward_of)
            if p is None:
                return dict(ok=False, error=err + ". Open the link in a browser and copy the coordinates from there.")
        elif p is None:
            return dict(ok=False, error="no coordinates in this link. Copy the coordinates themselves instead.")
    if p is None:
        return dict(ok=False, error="not read as coordinates. Examples: 21.4858, 39.1925 or 21°29'08.9\"N 39°11'33.0\"E")
    return dict(ok=True, **p)
