#!/usr/bin/env python3
"""URL normalization per DESIGN §3.10 (single implementation, golden-tested).

`normalize_url` is the dedup / ID / allowlist-comparison form: it strips one
leading ``www.`` when ``strip_www`` is set, drops the fragment, removes
tracking query parameters and sorts the rest.  For the *display* URL stored
in a record, callers pass ``strip_www=False`` so the fetched (final) URL is
preserved while every other rule is still applied (DESIGN §3.10.4/§3.10.8).
Normalization is idempotent.
"""
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

UNRESERVED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
DEFAULT_TRACKING_PARAMS = {
    "fbclid", "gclid", "mc_cid", "mc_eid", "_ga", "ref",
    "msclkid", "igshid",
}
_PCT_RE = re.compile(r"%([0-9A-Fa-f]{2})")


def pct_normalize(s, safe=""):
    """Decode %XX for unreserved chars, uppercase remaining hex, %-encode
    spaces / non-ASCII / controls.  Idempotent; never double-encodes."""
    if s is None:
        return ""
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "%" and i + 2 < len(s):
            hexv = s[i + 1:i + 3]
            if len(hexv) == 2 and all(c in "0123456789abcdefABCDEF" for c in hexv):
                decoded = chr(int(hexv, 16))
                if decoded in UNRESERVED:
                    out.append(decoded)
                else:
                    out.append("%" + hexv.upper())
                i += 3
                continue
        if ch == "%":
            out.append("%25")
            i += 1
            continue
        if ch in UNRESERVED or ch in safe:
            out.append(ch)
        elif ord(ch) < 128 and ch not in " \t\r\n" and ord(ch) >= 33:
            # reserved ASCII kept as-is (caller decides safe sets per part)
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append("%%%02X" % b)
        i += 1
    return "".join(out)


def _remove_dot_segments(path):
    """RFC 3986 §5.2.4 remove_dot_segments."""
    output = []
    inp = path
    while inp:
        if inp.startswith("../"):
            inp = inp[3:]
        elif inp.startswith("./"):
            inp = inp[2:]
        elif inp.startswith("/./"):
            inp = "/" + inp[3:]
        elif inp == "/.":
            inp = "/"
        elif inp.startswith("/../"):
            inp = "/" + inp[4:]
            if output:
                output.pop()
        elif inp == "/..":
            inp = "/"
            if output:
                output.pop()
        elif inp in (".", ".."):
            inp = ""
        else:
            # move first path segment (including leading slash if any)
            if inp.startswith("/"):
                nxt = inp.find("/", 1)
            else:
                nxt = inp.find("/")
            if nxt == -1:
                output.append(inp)
                inp = ""
            else:
                output.append(inp[:nxt])
                inp = inp[nxt:]
    return "".join(output)


def normalize_host(host, strip_www=True):
    if not host:
        return ""
    h = host.strip().lower()
    if h.endswith("."):
        h = h[:-1]
    if ":" in h and not h.startswith("["):  # IPv6 literal without brackets
        return h
    if h.startswith("[") and h.endswith("]"):
        return h
    try:
        h = h.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        pass
    if strip_www and h.startswith("www.") and "." in h[4:]:
        h = h[4:]
    return h


def host_of(url, strip_www=True):
    try:
        return normalize_host(urlsplit(url).hostname or "", strip_www=strip_www)
    except ValueError:
        return ""


def normalize_query(query, tracking_params=None):
    if tracking_params is None:
        tracking_params = DEFAULT_TRACKING_PARAMS
    deny_exact = {p.lower() for p in tracking_params}
    pairs = []
    for part in (query or "").split("&"):
        if part == "":
            continue
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = part, ""
        # decode plus-as-space then percent-decode for comparison/storage
        k_dec = unquote(k.replace("+", " "))
        v_dec = unquote(v.replace("+", " "))
        lk = k_dec.lower()
        if lk in deny_exact or lk.startswith("utm_"):
            continue
        pairs.append((k_dec, v_dec))
    pairs.sort(key=lambda kv: (kv[0], kv[1]))
    return "&".join(
        quote(k, safe="-._~") + "=" + quote(v, safe="-._~") for k, v in pairs
    ) if pairs else ""


def normalize_url(raw, strip_www=True, trailing_slash="strip",
                  tracking_params=None, keep_fragment=False):
    """Normalize an absolute URL per DESIGN §3.10.  See module docstring for
    the strip_www (dedup-key vs display) distinction."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = (parts.scheme or "https").lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    host = normalize_host(parts.hostname or "", strip_www=strip_www)
    netloc = ""
    if host:
        if ":" in host and not host.startswith("["):
            netloc_host = "[" + host + "]"
        else:
            netloc_host = host
        netloc = netloc_host
        try:
            port = parts.port
        except ValueError:
            port = None
        default_port = 80 if scheme == "http" else 443
        if port is not None and port != default_port:
            netloc += ":%d" % port
    path = parts.path or "/"
    # percent-normalize first so %2e becomes '.' before dot-segment removal
    path = pct_normalize(path, safe="/:@!$&'()*+,;=~%")
    # the safe set above keeps %XX triples (pct_normalize uppercases them);
    # stray '%' was already encoded to %25.
    path = re.sub(r"/{2,}", "/", path)
    path = _remove_dot_segments(path) or "/"
    if trailing_slash == "strip" and path != "/" and path.endswith("/"):
        path = path.rstrip("/")
        if path == "":
            path = "/"
    query = normalize_query(parts.query, tracking_params)
    fragment = ""
    if keep_fragment and parts.fragment:
        fragment = pct_normalize(parts.fragment, safe="-._~")
    return urlunsplit((scheme, netloc, path, query, fragment))


def page_key(url, **kw):
    """Dedup/identity key: normalized, fragment dropped, www stripped."""
    kw.setdefault("strip_www", True)
    kw["keep_fragment"] = False
    return normalize_url(url, **kw)


def display_url(url, **kw):
    """Record/display URL: normalized other than www (kept from final URL)."""
    kw.setdefault("strip_www", False)
    return normalize_url(url, **kw)


def with_fragment(url, anchor):
    if not anchor:
        return url
    frag = pct_normalize(anchor, safe="-._~")
    base = url.split("#", 1)[0]
    return base + "#" + frag


def url_matches_prefix(url, prefixes):
    """Path-prefix allowlist check on the normalized (www-stripped) URL."""
    if not prefixes:
        return True
    p = urlsplit(page_key(url)).path or "/"
    for pre in prefixes:
        pre_n = pre if pre.startswith("/") else "/" + pre
        if p == pre_n.rstrip("/") or p.startswith(pre_n):
            return True
        if pre_n.endswith("/") and p.startswith(pre_n):
            return True
    return False
