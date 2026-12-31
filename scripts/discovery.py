#!/usr/bin/env python3
"""Discovery document parsing for P1 (stdlib only): sitemap XML and
llms.txt link extraction.

Security posture:
- Sitemap XML is parsed with ElementTree after rejecting DOCTYPE /
  ENTITY declarations outright (no external entities are ever
  resolved; ElementTree does not fetch externals, and we refuse
  DTDs entirely). The DOCTYPE/ENTITY scan covers the *entire*
  bounded (post-decompression) buffer, not just a prolog prefix, so
  comment padding cannot hide a DTD whose internal entities would
  otherwise expand into <loc> values; a hit is a `parse_error`
  (counted by the caller in `sitemap_errors`). Size and entry-count
  caps are enforced by the caller (transport bound) and here during
  parsing (`total` counts every <loc> seen even after the
  stored-entry cap is reached, so truncation is visible, never
  silent).
- llms.txt handling extracts *links only*. An `llms-full.txt` link
  -- including percent-encoded spellings such as `llms%2dfull.txt`
  or `%6c%6cms-full.txt` -- is recognised and skipped (counted by
  the caller via the returned `full_skipped` count); the full-text
  variant is never fetched by the crawler and its content is never
  stored.
- Only absolute http/https URLs survive llms parsing; relative
  links are resolved against the llms.txt URL.
"""
import gzip
import io
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlsplit

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_HREF_RE = re.compile(r"""href\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.I)
_BARE_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_lastmod(value):
    """Parse an ISO-8601 sitemap <lastmod> to a POSIX timestamp (or
    None). Date-only values are treated as UTC midnight."""
    if not value:
        return None
    v = str(value).strip()
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        # date-only or "YYYY-MM-DD HH:MM:SS" shapes
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(v, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                dt = None
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_sitemap(data, max_bytes=5000000, max_urls=2000):
    """Parse sitemap XML bytes.

    Returns dict(kind, entries, total, truncated, error):
    - kind: "urlset" | "index" | None (on error)
    - entries: [{"loc": str, "lastmod": str|None, "lastmod_ts": float|None}]
      (for an index, entries are child sitemaps with lastmod None)
    - total: every <loc> seen, including past the storage cap
    - truncated: True when total > number stored due to max_urls
    - error: None or a short reason code (too_large, parse_error
      -- including any DOCTYPE/ENTITY declaration anywhere in the
      bounded buffer, empty)
    Namespace-agnostic (sitemap protocol namespaces are ignored).
    """
    out = {"kind": None, "entries": [], "total": 0, "truncated": False,
           "error": None}
    if data is None:
        out["error"] = "empty"
        return out
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    if data[:2] == b"\x1f\x8b":
        # Gzipped sitemap (MDN serves .xml.gz children): decompress
        # with a hard output bound so a gzip bomb cannot expand
        # past max_bytes in memory.
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                data = gz.read(int(max_bytes) + 1)
        except Exception:
            out["error"] = "parse_error"
            return out
    if len(data) > int(max_bytes):
        out["error"] = "too_large"
        return out
    if not data.strip():
        out["error"] = "empty"
        return out
    # Refuse DTDs anywhere in the entire bounded buffer (checked
    # after decompression, so gzipped sitemaps are covered too): a
    # prolog-prefix-only scan could be bypassed with comment padding
    # pushing <!DOCTYPE -- and its internal entities, which
    # ElementTree would expand into <loc> text -- past the window.
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        out["error"] = "parse_error"
        return out
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        # UTF-16 sitemaps carry NULs between ASCII bytes, which the
        # byte scan above cannot match; scan the decoded text too.
        try:
            text = data.decode("utf-16").lower()
        except Exception:
            text = ""
        if "<!doctype" in text or "<!entity" in text:
            out["error"] = "parse_error"
            return out
    try:
        root = ET.fromstring(data)
    except Exception:
        out["error"] = "parse_error"
        return out
    tag = _local(root.tag)
    if tag == "urlset":
        out["kind"] = "urlset"
        child_name = "url"
    elif tag == "sitemapindex":
        out["kind"] = "index"
        child_name = "sitemap"
    else:
        out["error"] = "unexpected_root"
        return out
    cap = int(max_urls)
    for child in root:
        if _local(child.tag) != child_name:
            continue
        loc = None
        lastmod = None
        for sub in child:
            name = _local(sub.tag)
            if name == "loc":
                loc = (sub.text or "").strip()
            elif name == "lastmod":
                lastmod = (sub.text or "").strip() or None
        if not loc:
            continue
        out["total"] += 1
        if len(out["entries"]) >= cap:
            out["truncated"] = True
            continue
        out["entries"].append({
            "loc": loc,
            "lastmod": lastmod,
            "lastmod_ts": parse_lastmod(lastmod) if lastmod else None,
        })
    if out["total"] > len(out["entries"]):
        out["truncated"] = True
    return out


def is_llms_full_url(url):
    try:
        path = urlsplit(url or "").path
    except Exception:
        return False
    # Percent-decode (repeatedly, for double-encoded spellings)
    # before comparing the basename, so `llms%2dfull.txt`,
    # `%6c%6cms-full.txt` etc. are recognised exactly like
    # `llms-full.txt`. Decoding the whole path first also turns an
    # encoded slash (%2f) into a separator for the basename split.
    decoded = path
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    base = decoded.lower().rstrip("/").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return base == "llms-full.txt"


def parse_llms_links(text, base_url, max_links=500):
    """Extract links from llms.txt markdown/plain text.

    Returns (links, full_skipped, truncated): absolute http/https
    URLs in document order (deduplicated), the count of skipped
    llms-full.txt links, and whether the link cap truncated the
    list. Bare URLs, markdown links and html hrefs are recognised.
    """
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = text or ""
    raw_links = []
    for m in _MD_LINK_RE.finditer(text):
        raw_links.append(m.group(1))
    for m in _HREF_RE.finditer(text):
        raw_links.append(m.group(1) or m.group(2) or "")
    for m in _BARE_URL_RE.finditer(text):
        raw_links.append(m.group(0).rstrip(".,;"))
    links, seen, full_seen = [], set(), set()
    full_skipped = 0
    total_seen = 0
    for raw in raw_links:
        raw = (raw or "").strip()
        if not raw or raw.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        abs_url = urljoin(base_url, raw)
        if urlsplit(abs_url).scheme.lower() not in ("http", "https"):
            continue
        if is_llms_full_url(abs_url):
            # The same URL is typically matched by both the markdown
            # and bare-URL patterns; count each distinct full-text
            # link once.
            if abs_url not in full_seen:
                full_seen.add(abs_url)
                full_skipped += 1
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        total_seen += 1
        if len(links) >= int(max_links):
            continue
        links.append(abs_url)
    return links, full_skipped, total_seen > len(links)
