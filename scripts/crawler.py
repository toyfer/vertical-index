#!/usr/bin/env python3
"""Vertical-index crawler / builder / validator / local search (stdlib only).

Commands: crawl, build (alias index), validate, search, heartbeat.
See docs/DESIGN.md; implementation notes in SCHEMA.md / docs/IMPLEMENTATION.md.
Determinism: records serialized id-ascending with fixed key order, gzip
mtime=0 level 9; unchanged records (core fields equal) are preserved
byte-identically by merge_records, including fetched_at.
"""
import argparse
import collections
import gzip
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from extract import (MAX_HEADING_PATH, collapse_ws, extract, parse_robots_directives,
                     section_snippet)
from robots9309 import Robots9309
from urlnorm import (display_url, host_of, normalize_host, normalize_url,
                     page_key, url_matches_prefix, with_fragment)

UA = "vertical-index-crawler/0.1 (+https://github.com/toyfer/vertical-index; contact: https://github.com/toyfer/vertical-index/issues)"
UA_TOKEN = "vertical-index-crawler"
SCHEMA_VERSION = 1
SNIPPET_MAX = 240
INDEX_SCHEMA = 1
DEFAULT_BASE_URL = "https://raw.githubusercontent.com/toyfer/vertical-index/main/"
MAX_RECORD_BYTES = 4096
SHARD_UNCOMPRESSED_LIMIT = 20 * 1024 * 1024
ITEMS_PER_REASON_CAP = 100

RECORD_FIELDS = ["id", "url", "canonical_url", "title", "heading",
                 "heading_path", "snippet", "lang", "source", "version",
                 "fetched_at", "content_type", "status", "license",
                 "robots_allowed", "noindex", "noarchive", "hash",
                 "page_hash", "lastmod", "snippet_chars", "snippet_strategy",
                 "schema_version"]
PROHIBITED_FIELDS = {"text", "body", "content", "html", "raw", "markdown",
                     "full_text", "paragraphs"}
ALLOWED_SKIPPED = {"robots_disallowed", "robots_unavailable", "noindex",
                   "noarchive", "nosnippet", "allowlist_out", "disallowed_path",
                   "host_stopped", "host_paused", "too_large", "not_html",
                   "duplicate", "removed_by_removals", "max_pages_exceeded",
                   "extract_error"}
ALLOWED_FAILED = {"http_401", "http_403", "http_429", "http_404", "http_410",
                  "http_5xx", "captcha_challenge", "timeout", "network_error",
                  "too_many_redirects", "extract_error"}
CAPTCHA_MARKERS = ("cf-challenge", "/cdn-cgi/challenge-platform/",
                   "challenges.cloudflare.com/challenge",
                   "checking your browser before you access",
                   "verify you are human", "are you a robot?")
SECRET_PATTERNS = [
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"xox[bpars]-[A-Za-z0-9-]{10,}"),
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def now_utc():
    return datetime.now(timezone.utc)


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def ordered_record(rec):
    return {k: rec[k] for k in RECORD_FIELDS if k in rec}


def record_line(rec):
    return json.dumps(ordered_record(rec), ensure_ascii=False,
                      separators=(",", ":"), sort_keys=False)


def serialize_records(records):
    lines = [record_line(r) for r in sorted(records, key=lambda r: r["id"])]
    return "".join(l + "\n" for l in lines).encode("utf-8")


def gzip_bytes(data):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=9, mtime=0,
                       fileobj=buf) as gz:
        gz.write(data)
    return buf.getvalue()


def write_shards(root, source_id, version, records):
    """Write docs.jsonl.gz (or shards/ if >limit). Returns (files, stats)."""
    base = Path(root) / "sources" / source_id / "versions" / version
    ordered = sorted(records, key=lambda r: r["id"])
    chunks, cur, cur_bytes = [], [], 0
    for rec in ordered:
        line = (record_line(rec) + "\n").encode("utf-8")
        if cur and cur_bytes + len(line) > SHARD_UNCOMPRESSED_LIMIT:
            chunks.append(cur)
            cur, cur_bytes = [], 0
        cur.append(line)
        cur_bytes += len(line)
    if cur or not chunks:
        chunks.append(cur)
    # clean previous shard outputs for this version
    shards_dir = base / "shards"
    if shards_dir.is_dir():
        for p in shards_dir.glob("*.gz"):
            p.unlink()
    single = base / "docs.jsonl.gz"
    if len(chunks) > 1 and single.exists():
        single.unlink()
    files = []
    total_raw = total_gz = 0
    for i, chunk in enumerate(chunks):
        raw = b"".join(chunk)
        gz = gzip_bytes(raw)
        if len(chunks) == 1:
            path = base / "docs.jsonl.gz"
        else:
            path = shards_dir / ("docs-%03d.jsonl.gz" % i)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gz)
        rel = path.relative_to(Path(root)).as_posix()
        files.append({"path": rel, "sha256": sha256_hex(gz),
                      "bytes": len(gz), "records": len(chunk)})
        total_raw += len(raw)
        total_gz += len(gz)
    stats = {"docs": len({r["canonical_url"] for r in ordered}),
             "sections": len(ordered), "uncompressed_bytes": total_raw,
             "gzip_bytes": total_gz}
    return files, stats


def read_shard_records(path):
    raw = gzip.decompress(Path(path).read_bytes())
    if not raw.strip():
        return []
    return [json.loads(l) for l in raw.decode("utf-8").splitlines() if l.strip()]


def git_head(root):
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            return out.stdout.strip() or None
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# config / removals
# --------------------------------------------------------------------------
def load_allowlist(root):
    return read_json(Path(root) / "config" / "allowlist.json")


def load_removals(root):
    p = Path(root) / "removals.json"
    if not p.exists():
        return []
    data = read_json(p)
    out = []
    for e in data.get("removals", []):
        u = e.get("url") if isinstance(e, dict) else str(e)
        if u:
            out.append(u)
    return out


def matches_removals(url_key, removals):
    for r in removals:
        rk = page_key(r)
        if url_key == rk or url_key.startswith(rk.rstrip("/") + "/"):
            return True
    return False


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------
class FetchResult:
    def __init__(self, status=None, final_url="", headers=None, body=b"",
                 error=None):
        self.status = status
        self.final_url = final_url
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body or b""
        self.error = error


class _LimitedRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5
    max_repeats = 5


class RealFetcher:
    def __init__(self, timeout=18, max_bytes=2000000, ua=UA):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.ua = ua
        self._opener = urllib.request.build_opener(_LimitedRedirect)

    def fetch(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": self.ua,
                                                    "Accept": "text/html,application/xhtml+xml"})
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read(self.max_bytes + 1)
                return FetchResult(status=resp.status, final_url=resp.geturl(),
                                   headers=dict(resp.headers.items()), body=body)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(200001)
            except Exception:
                body = b""
            return FetchResult(status=e.code, final_url=e.geturl() or url,
                               headers=dict(e.headers.items()) if e.headers else {},
                               body=body)
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            err = "timeout" if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower() else "network_error"
            return FetchResult(final_url=url, error=err)
        except (TimeoutError, OSError):
            return FetchResult(final_url=url, error="timeout")
        except Exception:
            return FetchResult(final_url=url, error="network_error")


class RateLimitedFetcher:
    """Per-host minimum delay (exact hostname). Delay can be raised after
    robots.txt (Crawl-delay) via set_delay."""
    def __init__(self, base, default_delay=1.0, sleep_fn=time.sleep,
                 clock=time.monotonic):
        self.base = base
        self.default_delay = default_delay
        self.sleep_fn = sleep_fn
        self.clock = clock
        self._last = {}
        self._delays = {}

    def set_delay(self, hostname, delay):
        h = (hostname or "").lower()
        cur = self._delays.get(h, self.default_delay)
        self._delays[h] = max(cur, float(delay))

    def fetch(self, url):
        host = (urlsplit(url).hostname or "").lower()
        delay = self._delays.get(host, self.default_delay)
        if host in self._last and delay > 0:
            wait = delay - (self.clock() - self._last[host])
            if wait > 0:
                self.sleep_fn(wait)
        self._last[host] = self.clock()
        return self.base.fetch(url)


def fetch_robots(base_url, fetcher):
    """RFC9309 fail-closed robots fetch. Returns dict with available, parser,
    http_status, sha256, policy, crawl_delay, requests_made."""
    host = urlsplit(base_url).hostname or ""
    robots_url = "https://%s/robots.txt" % host
    res = fetcher.fetch(robots_url)
    info = {"available": False, "parser": None, "http_status": res.status,
            "sha256": sha256_hex(res.body), "policy": "unavailable",
            "crawl_delay": None, "requests_made": 1, "url": robots_url}
    if res.error:
        return info
    if res.status == 200:
        text = res.body.decode("utf-8", errors="replace")
        stripped = text.strip()
        low = stripped.lower()
        if low.startswith("<"):
            return info  # HTML / parse failure -> fail closed
        has_known = any(k in low for k in ("user-agent", "sitemap:", "disallow:", "allow:", "crawl-delay"))
        if stripped and not has_known:
            return info
        parser = Robots9309.parse(text)
        info.update(available=True, parser=parser, policy="allowed",
                    crawl_delay=parser.crawl_delay(UA_TOKEN))
        return info
    if res.status in (404, 410):
        info.update(available=True, parser=Robots9309.parse(""), policy="allowed")
        return info
    return info  # 401/403/429/5xx/... fail closed


# --------------------------------------------------------------------------
# record building
# --------------------------------------------------------------------------
def make_record_id(source_id, canonical_url, heading_path, occurrence=1):
    path_joined = "\0".join(heading_path)
    suffix = ("\0#%d" % occurrence) if occurrence > 1 else ""
    payload = "%s\0%s\0%s%s" % (source_id, canonical_url, path_joined, suffix)
    return sha256_hex(payload)[:16]


def build_records(cfg, extraction, final_display_url, canonical_key,
                  fetched_at, status, content_type, lastmod):
    source_id = cfg["id"]
    version = cfg.get("version", "current")
    title = extraction["title"]
    page_hash = sha256_hex(extraction["whole_text"])
    license_obj = {"id": cfg["license"]["id"], "url": cfg["license"]["url"],
                   "attribution": cfg["license"]["attribution"]}
    lang = extraction.get("lang") or cfg.get("languages", [""])[0]
    seen_paths = collections.Counter()
    records = []
    meta_desc = extraction.get("meta_description") or ""
    for idx, sec in enumerate(extraction["sections"]):
        path = list(sec.heading_path) if sec.heading_path else [sec.heading or title]
        path = [trunc_h(p) for p in path][:MAX_HEADING_PATH] or [title]
        heading = trunc_h(sec.heading or path[-1])
        key = (canonical_key, tuple(path))
        seen_paths[key] += 1
        rid = make_record_id(source_id, canonical_key, path, seen_paths[key])
        snippet, strategy = section_snippet(sec, idx == 0, meta_desc)
        snippet = snippet[:SNIPPET_MAX]
        sec_hash = sha256_hex(collapse_ws(sec.heading + " " + sec.prose()))
        url = with_fragment(final_display_url, sec.anchor) if sec.anchor else final_display_url
        rec = {
            "id": rid,
            "url": url,
            "canonical_url": canonical_key,
            "title": title,
            "heading": heading,
            "heading_path": path,
            "snippet": snippet,
            "lang": lang,
            "source": source_id,
            "version": version,
            "fetched_at": fetched_at,
            "content_type": content_type or "text/html",
            "status": int(status),
            "license": dict(license_obj),
            "robots_allowed": True,
            "noindex": False,
            "noarchive": False,
            "hash": sec_hash,
            "page_hash": page_hash,
            "lastmod": lastmod,
            "snippet_chars": len(snippet),
            "snippet_strategy": strategy,
            "schema_version": SCHEMA_VERSION,
        }
        records.append(ordered_record(rec))
    return records


def trunc_h(text):
    from extract import trunc as _trunc
    return _trunc(text or "", 120)


def http_date_to_iso(value):
    if not value:
        return None
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(value)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return iso_z(dt)
    except Exception:
        return None


def merge_records(old_records, new_records):
    """Per-id merge: core-equal records keep the old record verbatim
    (byte-identical incl. fetched_at/page_hash). Returns (merged, diff)."""
    old_by_id = {r["id"]: r for r in old_records}
    merged = []
    added = changed = unchanged = 0
    volatile = {"fetched_at", "page_hash", "lastmod"}
    new_ids = set()
    for rec in new_records:
        new_ids.add(rec["id"])
        old = old_by_id.get(rec["id"])
        if old is None:
            merged.append(ordered_record(rec))
            added += 1
            continue
        core_new = {k: v for k, v in rec.items() if k not in volatile}
        core_old = {k: v for k, v in old.items() if k not in volatile}
        if core_new == core_old:
            merged.append(ordered_record(old))
            unchanged += 1
        else:
            merged.append(ordered_record(rec))
            changed += 1
    removed = len([i for i in old_by_id if i not in new_ids])
    merged.sort(key=lambda r: r["id"])
    return merged, {"added": added, "changed": changed,
                    "removed": removed, "unchanged": unchanged}


# --------------------------------------------------------------------------
# crawl one source
# --------------------------------------------------------------------------
def crawl_source(cfg, fetcher, removals=(), now_fn=now_utc, limit_pages=None,
                 hosts_state=None, force_unpause=False):
    source_id = cfg["id"]
    hosts_set = {normalize_host(h, True) for h in cfg.get("hosts", [])}
    prefixes = cfg.get("path_prefixes") or ["/"]
    strip_www = cfg.get("strip_www", True)
    max_bytes = int(cfg.get("max_response_bytes", 2000000))
    max_pages = int(limit_pages if limit_pages is not None
                    else cfg.get("max_pages", 300))
    cfg_delay = float((cfg.get("rate_limit") or {}).get("delay_seconds", 1.0))

    def key_of(u):
        return normalize_url(u, strip_www=strip_www)

    def disp_of(u):
        return normalize_url(u, strip_www=False)

    def in_scope(disp):
        if host_of(disp, True) not in hosts_set:
            return False
        return url_matches_prefix(disp, prefixes)

    def out_reason(disp):
        return "allowlist_out" if host_of(disp, True) not in hosts_set else "disallowed_path"

    seen = {}
    counted = set()
    skipped_counter = collections.Counter()
    failed_counter = collections.Counter()
    skipped_items, failed_items = [], []
    stop_reasons = set()

    def record_skip(key, reason, url):
        if key in counted:
            return
        counted.add(key)
        seen[key] = reason
        skipped_counter[reason] += 1
        skipped_items.append({"url": url, "reason": reason})

    def record_fail(key, reason, url, status=None):
        if key in counted:
            return
        counted.add(key)
        seen[key] = reason
        failed_counter[reason] += 1
        item = {"url": url, "reason": reason}
        if status is not None:
            item["status"] = int(status)
        failed_items.append(item)

    queue = collections.deque()
    queued = set()
    for seed in cfg.get("seeds", []):
        k = key_of(seed)
        if k and k not in queued and k not in counted:
            queue.append((k, disp_of(seed)))
            queued.add(k)

    robots_cache = {}
    robots_requests = 0

    def robots_for(disp_url):
        nonlocal robots_requests
        hk = host_of(disp_url, True)
        if hk not in robots_cache:
            info = fetch_robots(disp_url, fetcher)
            robots_requests += info.get("requests_made", 1)
            robots_cache[hk] = info
            disp_host = urlsplit(disp_url).hostname or ""
            if hasattr(fetcher, "set_delay"):
                fetcher.set_delay(disp_host, max(cfg_delay, info.get("crawl_delay") or 0))
                fetcher.set_delay(hk, max(cfg_delay, info.get("crawl_delay") or 0))
        return robots_cache[hk]

    paused_hosts = set()
    if hosts_state and not force_unpause:
        for hk, entry in (hosts_state.get("hosts") or {}).items():
            if (entry.get("health") or {}).get("paused"):
                paused_hosts.add(normalize_host(hk, True))

    records = []
    processed_canonical = {}
    stopped = {}
    consec_5xx = collections.Counter()
    fetch_attempts = 0
    fetched_pages = 0
    noheadings = 0
    fingerprints = {}
    fetched_from = fetched_to = None

    while queue:
        key, disp = queue.popleft()
        queued.discard(key)
        if key in counted or seen.get(key) == "fetched":
            continue
        # Budget semantics: max_pages caps *fetched* (record-contributing)
        # pages; non-contributing attempts (redirect-out, too_large,
        # not_html, errors) do not consume it, but a hard safety cap of
        # 4x attempts prevents unbounded fetching. Remaining queued URLs
        # are all accounted as max_pages_exceeded.
        if fetched_pages >= max_pages or fetch_attempts >= max_pages * 4:
            record_skip(key, "max_pages_exceeded", disp)
            continue
        hk = host_of(disp, True)
        if hk in stopped:
            record_skip(key, "host_stopped", disp)
            continue
        if hk in paused_hosts:
            record_skip(key, "host_paused", disp)
            continue
        rinfo = robots_for(disp)
        if not rinfo["available"]:
            record_skip(key, "robots_unavailable", disp)
            continue
        if not rinfo["parser"].can_fetch(UA_TOKEN, disp):
            record_skip(key, "robots_disallowed", disp)
            continue
        if matches_removals(key, list(removals)):
            record_skip(key, "removed_by_removals", disp)
            continue
        res = fetcher.fetch(disp)
        fetch_attempts += 1
        now_dt = now_fn()
        fetched_at = iso_z(now_dt)
        if fetched_from is None:
            fetched_from = fetched_at
        fetched_to = fetched_at
        if res.error:
            reason = "timeout" if res.error == "timeout" else "network_error"
            record_fail(key, reason, disp)
            continue
        status = res.status
        # Link/canonical resolution must use the *raw* final URL: the
        # normalized display form strips trailing slashes, which would
        # misresolve relative hrefs on directory pages (e.g. /3/tutorial/).
        resolution_base = res.final_url or disp
        final_disp = disp_of(resolution_base)
        final_key = key_of(final_disp)
        if host_of(final_disp, True) not in hosts_set or not url_matches_prefix(final_disp, prefixes):
            record_skip(key, out_reason(final_disp), disp)
            seen.setdefault(final_key, "fetched")
            continue
        if status in (401, 403, 429):
            record_fail(key, "http_%d" % status, disp, status)
            stopped[hk] = "http_%d" % status
            stop_reasons.add("http_%d" % status)
            continue
        if status is not None and 500 <= status <= 599:
            record_fail(key, "http_5xx", disp, status)
            consec_5xx[hk] += 1
            if consec_5xx[hk] >= 5:
                stopped[hk] = "http_5xx"
                stop_reasons.add("http_5xx")
            continue
        if status in (404, 410):
            record_fail(key, "http_%d" % status, disp, status)
            continue
        if status != 200:
            reason = "too_many_redirects" if status and 300 <= status < 400 else "http_%s" % status
            if reason.startswith("http_") and reason not in ALLOWED_FAILED:
                reason = "network_error"
            record_fail(key, reason, disp, status)
            continue
        consec_5xx[hk] = 0
        body = res.body or b""
        if hk not in fingerprints:
            fingerprints[hk] = {
                "root_sha256": sha256_hex(body),
                "etag": res.headers.get("etag"),
                "last_modified": res.headers.get("last-modified"),
            }
        clen = res.headers.get("content-length")
        if len(body) > max_bytes or (clen and clen.isdigit() and int(clen) > max_bytes):
            record_skip(key, "too_large", disp)
            continue
        sample = body[:120000].decode("utf-8", errors="ignore").lower()
        if res.headers.get("cf-mitigated", "").lower() == "challenge" or \
                any(m in sample for m in CAPTCHA_MARKERS):
            record_fail(key, "captcha_challenge", disp, status)
            stopped[hk] = "captcha_challenge"
            stop_reasons.add("captcha_challenge")
            continue
        ctype = (res.headers.get("content-type") or "").split(";")[0].strip().lower()
        charset = None
        m = re.search(br"charset=([\w\-]+)", body[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
        if not charset:
            m = re.search(r"charset=([\w\-]+)", res.headers.get("content-type", ""), re.I)
            if m:
                charset = m.group(1)
        try:
            text = body.decode(charset or "utf-8", errors="replace")
        except (LookupError, UnicodeDecodeError):
            text = body.decode("utf-8", errors="replace")
        sniff_html = ("<" in text[:2000] and ("<html" in text[:2000].lower()
                                             or "<!doctype" in text[:2000].lower()
                                             or "<body" in text[:4000].lower()))
        if ctype and "html" not in ctype and not sniff_html:
            record_skip(key, "not_html", disp)
            continue
        try:
            extraction = extract(text, final_disp)
            directives = parse_robots_directives(extraction["meta_robots"])
            directives |= parse_robots_directives([res.headers.get("x-robots-tag", "")])
            if "noindex" in directives:
                record_skip(key, "noindex", disp)
                continue
            if "noarchive" in directives:
                record_skip(key, "noarchive", disp)
                continue
            if "nosnippet" in directives:
                record_skip(key, "nosnippet", disp)
                continue
            canonical_key, canonical_disp = final_key, final_disp
            chref = extraction.get("canonical_href")
            if chref:
                abs_can = urljoin(resolution_base, chref)
                if host_of(abs_can, True) in hosts_set and url_matches_prefix(abs_can, prefixes):
                    canonical_key = key_of(abs_can)
                    canonical_disp = disp_of(abs_can)
            if canonical_key in processed_canonical and \
                    processed_canonical[canonical_key] != key:
                record_skip(key, "duplicate", disp)
                continue
            processed_canonical[canonical_key] = key
            lastmod = http_date_to_iso(res.headers.get("last-modified"))
            page_records = build_records(cfg, extraction, final_disp,
                                         canonical_key, fetched_at, status,
                                         ctype or "text/html", lastmod)
        except Exception:
            record_fail(key, "extract_error", disp, status)
            continue
        records.extend(page_records)
        fetched_pages += 1
        if extraction.get("noheadings_fallback"):
            noheadings += 1
        seen[key] = "fetched"
        seen.setdefault(final_key, "fetched")
        if "nofollow" not in directives:
            for href in extraction["links"]:
                h = (href or "").strip()
                if not h or h.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                    continue
                abs_url = urljoin(resolution_base, h)
                if urlsplit(abs_url).scheme.lower() not in ("http", "https"):
                    continue
                lk = key_of(abs_url)
                if not lk or lk in seen or lk in queued or lk in counted:
                    continue
                ldisp = disp_of(abs_url)
                if not in_scope(ldisp):
                    record_skip(lk, out_reason(ldisp), ldisp)
                    continue
                queue.append((lk, ldisp))
                queued.add(lk)

    accounted = fetched_pages + sum(skipped_counter.values()) + sum(failed_counter.values())
    return {
        "records": records,
        "counts": {"fetched": fetched_pages,
                   "skipped": sum(skipped_counter.values()),
                   "failed": sum(failed_counter.values())},
        "accounted": accounted,
        "skipped_counter": dict(skipped_counter),
        "failed_counter": dict(failed_counter),
        "skipped_items": skipped_items,
        "failed_items": failed_items,
        "requests": robots_requests + fetch_attempts,
        "fetch_attempts": fetch_attempts,
        "fetched_from": fetched_from,
        "fetched_to": fetched_to,
        "noheadings_fallback": noheadings,
        "stopped": stopped,
        "stop_reasons": sorted(stop_reasons),
        "robots": robots_cache,
        "fingerprints": fingerprints,
    }


# --------------------------------------------------------------------------
# manifest / catalog / hosts state
# --------------------------------------------------------------------------
def cap_items(items):
    by_reason = collections.defaultdict(list)
    for it in items:
        by_reason[it["reason"]].append(it)
    out, truncated = [], False
    for reason in sorted(by_reason):
        lst = by_reason[reason]
        if len(lst) > ITEMS_PER_REASON_CAP:
            truncated = True
        out.extend(lst[:ITEMS_PER_REASON_CAP])
    return out, truncated


def build_manifest(cfg, files, stats, crawl_info, diff, counts,
                   skipped_counter, failed_counter, skipped_items,
                   failed_items, stop_reasons, removals_applied,
                   built_at, updated_at, snapshot_commit, noheadings=0):
    stats = dict(stats)
    stats["noheadings_fallback"] = int(noheadings)
    skip_items, skip_trunc = cap_items(skipped_items)
    fail_items, fail_trunc = cap_items(failed_items)
    failed_list = []
    for reason in sorted(failed_counter):
        entry = {"reason": reason, "count": int(failed_counter[reason])}
        if reason in (stop_reasons or []):
            entry["stopped_host"] = True
        failed_list.append(entry)
    version_obj = {
        "version": cfg.get("version", "current"),
        "snapshot_commit": snapshot_commit,
        "built_at": built_at,
        "index_schema": INDEX_SCHEMA,
        "stats": stats,
        "files": files,
        "crawl": crawl_info,
        "diff": diff,
        "counts": counts,
        "skipped": [{"reason": r, "count": int(skipped_counter[r])}
                    for r in sorted(skipped_counter)],
        "failed": failed_list,
        "skipped_items": skip_items,
        "failed_items": fail_items,
        "skipped_items_truncated": skip_trunc,
        "failed_items_truncated": fail_trunc,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "source_id": cfg["id"],
        "updated_at": updated_at,
        "built_at": built_at,
        "snippet_max_chars": SNIPPET_MAX,
        "ua": UA,
        "robots_policy": "RFC9309",
        "versions": [version_obj],
        "removals_applied": int(removals_applied),
    }


def manifest_files(root, source_id):
    mpath = Path(root) / "sources" / source_id / "manifest.json"
    if mpath.exists():
        man = read_json(mpath)
        out = []
        for v in man.get("versions", []):
            for f in v.get("files", []):
                out.append(Path(root) / f["path"])
        return out
    base = Path(root) / "sources" / source_id / "versions"
    if base.is_dir():
        return sorted(base.rglob("docs*.jsonl.gz"))
    return []


def load_existing_records(root, source_id):
    records = []
    for p in manifest_files(root, source_id):
        if p.exists():
            records.extend(read_shard_records(p))
    return records


def build_catalog(root, allowlist, fallback_now=None, hosts_state=None):
    base_url = (allowlist.get("distribution") or {}).get("base_url", DEFAULT_BASE_URL)
    sources = []
    updated_candidates = []
    paused_hosts = set()
    if hosts_state:
        for hk, entry in (hosts_state.get("hosts") or {}).items():
            if (entry.get("health") or {}).get("paused"):
                paused_hosts.add(normalize_host(hk, True))
    for cfg in sorted(allowlist.get("sources", []), key=lambda c: c["id"]):
        sid = cfg["id"]
        mpath = Path(root) / "sources" / sid / "manifest.json"
        if not mpath.exists():
            continue
        man = read_json(mpath)
        updated_candidates.append(man.get("updated_at") or "")
        docs = sections = skipped = failed = 0
        versions = []
        for v in man.get("versions", []):
            st = v.get("stats") or {}
            ct = v.get("counts") or {}
            docs += int(st.get("docs", 0))
            sections += int(st.get("sections", 0))
            skipped += int(ct.get("skipped", 0))
            failed += int(ct.get("failed", 0))
            first_file = (v.get("files") or [{}])[0].get("path", "")
            versions.append({"version": v.get("version", "current"),
                             "sections": int(st.get("sections", 0)),
                             "docs": int(st.get("docs", 0)),
                             "docs_path": first_file})
        cfg_hosts_norm = {normalize_host(h, True) for h in cfg.get("hosts", [])}
        status = "paused" if cfg_hosts_norm & paused_hosts else cfg.get("status", "active")
        sources.append({
            "id": sid,
            "name": cfg.get("name", sid),
            "hosts": cfg.get("hosts", []),
            "languages": cfg.get("languages", []),
            "status": status,
            "license": cfg["license"],
            "manifest": "sources/%s/manifest.json" % sid,
            "manifest_sha256": sha256_hex(mpath.read_bytes()),
            "updated_at": man.get("updated_at"),
            "counts": {"docs": docs, "sections": sections,
                       "skipped": skipped, "failed": failed},
            "versions": versions,
        })
    updated = max([u for u in updated_candidates if u], default=None) \
        or iso_z(fallback_now or now_utc())
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": updated,
        "snippet_max_chars": SNIPPET_MAX,
        "distribution": {"base_url": base_url},
        "sources": sources,
    }


def write_catalog(root, allowlist, hosts_state=None):
    cat = build_catalog(root, allowlist, hosts_state=hosts_state)
    write_json(Path(root) / "catalog.json", cat)
    return cat


def load_hosts_state(root):
    p = Path(root) / "_state" / "hosts.json"
    if p.exists():
        try:
            data = read_json(p)
            if isinstance(data, dict) and isinstance(data.get("hosts"), dict):
                return data
        except Exception:
            pass
    return {"schema_version": 1, "updated_at": None, "hosts": {}}


def save_hosts_state(root, state, at=None):
    state["schema_version"] = 1
    state["updated_at"] = iso_z(at or now_utc())
    write_json(Path(root) / "_state" / "hosts.json", state)


_COOLDOWN_HOURS = [6, 24, 72, 168]


def update_hosts_state(state, cfg, crawl_result, at_dt):
    """Fingerprints only on per-host success; health always (DESIGN §5.5)."""
    at = iso_z(at_dt)
    hosts = state.setdefault("hosts", {})
    robots = crawl_result.get("robots") or {}
    stopped = crawl_result.get("stopped") or {}
    fps = crawl_result.get("fingerprints") or {}
    for raw_host in cfg.get("hosts", []):
        hk = normalize_host(raw_host, True)
        entry = hosts.setdefault(hk, {"fingerprints": {}, "robots": {},
                                      "health": {}})
        entry.setdefault("fingerprints", {})
        entry.setdefault("health", {})
        rinfo = robots.get(hk)
        if rinfo:
            entry["robots"] = {
                "fetched_at": at,
                "http_status": rinfo.get("http_status"),
                "sha256": rinfo.get("sha256"),
                "policy": rinfo.get("policy"),
                "ttl_hours": 168,
            }
        success = bool(rinfo and rinfo.get("available") and hk not in stopped)
        health = entry["health"]
        health["last_checked_at"] = at
        if success:
            if rinfo.get("sha256") is not None:
                entry["fingerprints"]["robots_sha256"] = rinfo.get("sha256")
            for k, v in (fps.get(hk) or {}).items():
                if v is not None:
                    entry["fingerprints"][k] = v
            health.update({"last_success_at": at, "last_status": "ok",
                           "consecutive_failures": 0, "cooldown_until": None,
                           "paused": False, "pause_reason": None})
        else:
            n = int(health.get("consecutive_failures") or 0) + 1
            if rinfo and not rinfo.get("available"):
                reason = "robots_unavailable"
            elif hk in stopped:
                reason = stopped[hk]
            else:
                reason = "failed"
            hours = _COOLDOWN_HOURS[min(n - 1, len(_COOLDOWN_HOURS) - 1)]
            health.update({
                "last_status": reason,
                "consecutive_failures": n,
                "cooldown_until": iso_z(at_dt + timedelta(hours=hours)),
            })
            if reason == "robots_unavailable" and n >= 2:
                health.update({"paused": True, "pause_reason": "robots_unavailable"})
            elif n >= 3:
                health.update({"paused": True, "pause_reason": reason})
    return state


def write_source_json(root, cfg):
    write_json(Path(root) / "sources" / cfg["id"] / "source.json", cfg)


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------
def validate(root):
    root = Path(root)
    errors, warnings = [], []
    try:
        allowlist = load_allowlist(root)
    except Exception as e:
        return ["allowlist unreadable: %s" % e], warnings
    cfgs = {c["id"]: c for c in allowlist.get("sources", [])}
    removals = load_removals(root)
    hosts_state = load_hosts_state(root)
    # hosts state checks
    for hk, entry in (hosts_state.get("hosts") or {}).items():
        health = entry.get("health") or {}
        cf = health.get("consecutive_failures")
        if cf is not None and (not isinstance(cf, int) or cf < 0):
            errors.append("hosts.json %s: bad consecutive_failures" % hk)
        cd = health.get("cooldown_until")
        if cd is not None:
            try:
                datetime.strptime(cd, "%Y-%m-%dT%H:%M:%SZ")
                if health.get("consecutive_failures"):
                    hrs = (datetime.strptime(cd, "%Y-%m-%dT%H:%M:%SZ") -
                           datetime.strptime(health.get("last_checked_at"),
                                             "%Y-%m-%dT%H:%M:%SZ")).total_seconds() / 3600
                    if hrs > 7 * 24 + 1:
                        errors.append("hosts.json %s: cooldown exceeds 7d" % hk)
            except Exception:
                errors.append("hosts.json %s: bad cooldown_until" % hk)
    catalog_path = root / "catalog.json"
    if not catalog_path.exists():
        return errors + ["catalog.json missing"], warnings
    catalog = read_json(catalog_path)
    if catalog.get("schema_version") != 1:
        errors.append("catalog schema_version != 1")
    if catalog.get("snippet_max_chars") != SNIPPET_MAX:
        errors.append("catalog snippet_max_chars != 240")
    cat_ids = set()
    for src in catalog.get("sources", []):
        sid = src.get("id")
        cat_ids.add(sid)
        if sid not in cfgs:
            errors.append("catalog source %s not in allowlist" % sid)
            continue
        cfg = cfgs[sid]
        mpath = root / src.get("manifest", "")
        if not mpath.exists():
            errors.append("%s: manifest missing" % sid)
            continue
        if sha256_hex(mpath.read_bytes()) != src.get("manifest_sha256"):
            errors.append("%s: manifest_sha256 mismatch" % sid)
        man = read_json(mpath)
        if man.get("schema_version") != 1 or man.get("source_id") != sid:
            errors.append("%s: bad manifest header" % sid)
        for v in man.get("versions", []):
            counts = v.get("counts") or {}
            skip_sum = sum(e.get("count", 0) for e in v.get("skipped", []))
            fail_sum = sum(e.get("count", 0) for e in v.get("failed", []))
            if skip_sum != counts.get("skipped"):
                errors.append("%s: skipped count %s != reasons sum %s"
                              % (sid, counts.get("skipped"), skip_sum))
            if fail_sum != counts.get("failed"):
                errors.append("%s: failed count %s != reasons sum %s"
                              % (sid, counts.get("failed"), fail_sum))
            for e in v.get("skipped", []):
                if e.get("reason") not in ALLOWED_SKIPPED:
                    errors.append("%s: unknown skipped reason %s" % (sid, e.get("reason")))
            for e in v.get("failed", []):
                if e.get("reason") not in ALLOWED_FAILED:
                    errors.append("%s: unknown failed reason %s" % (sid, e.get("reason")))
            for items_key, trunc_key, total in (
                    ("skipped_items", "skipped_items_truncated", counts.get("skipped", 0)),
                    ("failed_items", "failed_items_truncated", counts.get("failed", 0))):
                per = collections.Counter(i.get("reason") for i in v.get(items_key, []))
                for r, n in per.items():
                    if n > ITEMS_PER_REASON_CAP:
                        errors.append("%s: %s exceeds per-reason cap %s" % (sid, items_key, r))
                if any(n >= total for n in per.values()) and len(per) == 1 and total > ITEMS_PER_REASON_CAP:
                    pass
                if v.get(items_key) and sum(per.values()) < total and not v.get(trunc_key):
                    # only an error if truncation actually needed for a reason
                    reason_counts = {}
                    for e in (v.get("skipped") or []) + (v.get("failed") or []):
                        reason_counts[e.get("reason")] = e.get("count", 0)
                    if any(reason_counts.get(r, 0) > ITEMS_PER_REASON_CAP
                           for r in per):
                        errors.append("%s: %s truncated without flag" % (sid, items_key))
            all_records = []
            for f in v.get("files", []):
                fp = root / f["path"]
                if not fp.exists():
                    errors.append("%s: file missing %s" % (sid, f["path"]))
                    continue
                data = fp.read_bytes()
                if len(data) > 100 * 1024 * 1024:
                    errors.append("%s: file >100MB %s" % (sid, f["path"]))
                if sha256_hex(data) != f.get("sha256") or len(data) != f.get("bytes"):
                    errors.append("%s: file sha/bytes mismatch %s" % (sid, f["path"]))
                try:
                    recs = read_shard_records(fp)
                except Exception as ex:
                    errors.append("%s: unreadable shard %s: %s" % (sid, f["path"], ex))
                    continue
                if len(recs) != f.get("records"):
                    errors.append("%s: records count mismatch %s" % (sid, f["path"]))
                raw = gzip.decompress(data)
                if gzip_bytes(raw) != data:
                    errors.append("%s: shard not deterministic gzip %s" % (sid, f["path"]))
                if serialize_records(recs) != raw:
                    errors.append("%s: shard not byte-stable serialization %s" % (sid, f["path"]))
                all_records.extend(recs)
            ids = [r.get("id") for r in all_records]
            if len(ids) != len(set(ids)):
                errors.append("%s: duplicate record ids" % sid)
            if ids != sorted(ids):
                errors.append("%s: records not id-sorted" % sid)
            st = v.get("stats") or {}
            if st.get("sections") != len(all_records):
                errors.append("%s: stats.sections mismatch" % sid)
            hosts_norm = {normalize_host(h, True) for h in cfg.get("hosts", [])}
            for r in all_records:
                errs = validate_record(r, cfg, hosts_norm, removals)
                for e in errs:
                    errors.append("%s id=%s: %s" % (sid, r.get("id"), e))
                for field in ("title", "heading", "snippet", "url"):
                    if EMAIL_RE.search(str(r.get(field, ""))):
                        warnings.append("%s id=%s: email-like pattern in %s"
                                        % (sid, r.get("id"), field))
                    for pat in SECRET_PATTERNS:
                        if pat.search(str(r.get(field, ""))):
                            errors.append("%s id=%s: secret-like pattern in %s"
                                          % (sid, r.get("id"), field))
            # robots_unavailable must have no records from a host that failed robots
            if any(e.get("reason") == "robots_unavailable" for e in v.get("skipped", [])) \
                    and counts.get("fetched", 0) == 0 and all_records:
                errors.append("%s: records present despite robots_unavailable-only crawl" % sid)
    # secret scan over repo text files (excluding .git/tests/docs history)
    for p in root.rglob("*"):
        if ".git" in p.parts or "tests" in p.parts or p.is_dir():
            continue
        if p.suffix in (".json", ".md", ".py", ".yml", ".yaml", ".toml") or p.name in ("LICENSE",):
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            if p.suffix == ".gz":
                continue
            for pat in SECRET_PATTERNS:
                if pat.search(text):
                    errors.append("secret-like pattern in %s" % p.relative_to(root))
                    break
    return errors, warnings


def validate_record(r, cfg, hosts_norm, removals):
    errs = []
    extra = set(r.keys()) - set(RECORD_FIELDS)
    if extra:
        errs.append("unknown/prohibited fields %s" % sorted(extra))
    if set(r.keys()) & PROHIBITED_FIELDS:
        errs.append("prohibited fields present")
    for f in RECORD_FIELDS:
        if f not in r:
            errs.append("missing field %s" % f)
    if errs:
        return errs
    if r["source"] != cfg["id"] or r["version"] != cfg.get("version", "current"):
        errs.append("source/version mismatch")
    if len(r["snippet"]) > SNIPPET_MAX or r["snippet_chars"] != len(r["snippet"]):
        errs.append("snippet bound/chars mismatch")
    if len(r["title"]) > 300:
        errs.append("title >300")
    if len(r["heading"]) > 120 or len(r["heading_path"]) > MAX_HEADING_PATH \
            or any(len(h) > 120 for h in r["heading_path"]):
        errs.append("heading/heading_path bound")
    if not r["robots_allowed"] or r["noindex"] or r["noarchive"]:
        errs.append("robots/noindex/noarchive invariant")
    if r["license"] != cfg["license"]:
        errs.append("license mismatch with allowlist")
    for u in (r["url"], r["canonical_url"]):
        if host_of(u, True) not in hosts_norm:
            errs.append("host not in allowlist: %s" % u)
        if matches_removals(page_key(u), removals):
            errs.append("removals match: %s" % u)
    if record_line(r).encode("utf-8").__len__() > MAX_RECORD_BYTES:
        errs.append("record >4KB")
    # id check: try occurrence suffixes 1..8
    ok = any(make_record_id(r["source"], r["canonical_url"],
                            r["heading_path"], n) == r["id"]
             for n in range(1, 9))
    if not ok:
        errs.append("id does not recompute")
    # Markup *residue* (unparsed tags) is forbidden, but documentation text
    # legitimately mentions tags (MDN: "add a <link> element", CSP docs
    # discussing <script> elements) and RFC ABNF uses <...> placeholders.
    # html.parser text can only contain such mentions as escaped text, so
    # flag only attribute-bearing tag shapes, i.e. real unparsed markup.
    snip = r["snippet"]
    if re.search(r"</?[a-zA-Z][^>]*\s(?:class|id|href|src)=", snip):
        errs.append("snippet contains HTML tag residue")
    return errs


# --------------------------------------------------------------------------
# local search (FTS5 trigram + LIKE fallback), DESIGN §6.2
# --------------------------------------------------------------------------
def load_catalog_records(root):
    root = Path(root)
    cat_path = root / "catalog.json"
    records = []
    if cat_path.exists():
        cat = read_json(cat_path)
        for src in cat.get("sources", []):
            man = read_json(root / src["manifest"])
            for v in man.get("versions", []):
                for f in v.get("files", []):
                    records.extend(read_shard_records(root / f["path"]))
        return records
    for p in sorted(root.glob("sources/*/versions/**/*.jsonl.gz")):
        records.extend(read_shard_records(p))
    return records


def search_records(records, query, limit=5, source=None):
    limit = max(1, min(int(limit or 5), 10))
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE docs (doc_rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,"
        " url TEXT NOT NULL, title TEXT NOT NULL, heading TEXT NOT NULL,"
        " heading_path TEXT NOT NULL, snippet TEXT NOT NULL, source TEXT NOT NULL,"
        " version TEXT NOT NULL, lang TEXT NOT NULL, fetched_at TEXT NOT NULL,"
        " license_json TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL)")
    conn.execute(
        "CREATE VIRTUAL TABLE docs_fts USING fts5(title, heading, heading_path,"
        " snippet, content='docs', content_rowid='doc_rowid', tokenize='trigram')")
    rows = []
    for i, r in enumerate(records, start=1):
        rows.append((i, r["id"], r["url"], r["title"], r["heading"],
                     json.dumps(r["heading_path"], ensure_ascii=False),
                     r["snippet"], r["source"], r["version"], r["lang"],
                     r["fetched_at"],
                     json.dumps(r["license"], ensure_ascii=False, sort_keys=True),
                     sha256_hex(r["id"])))
    conn.executemany("INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('integrity-check')")
    results = []

    def to_result(row, hit_snippet=None, score=0):
        (_rowid, rid, url, title, heading, hpath, snippet, src, ver, lang,
         fetched, lic) = row
        return {"id": rid, "url": url, "title": title, "heading": heading,
                "heading_path": json.loads(hpath),
                "snippet": hit_snippet or snippet, "source": src,
                "version": ver, "lang": lang, "fetched_at": fetched,
                "license": json.loads(lic), "score": score}

    cols = ("d.doc_rowid, d.id, d.url, d.title, d.heading, d.heading_path,"
            " d.snippet, d.source, d.version, d.lang, d.fetched_at, d.license_json")
    if len(query) >= 3:
        phrase = '"' + query.replace('"', '""') + '"'
        sql = ("SELECT %s, bm25(docs_fts, 10.0, 8.0, 5.0, 1.0) AS rank,"
               " snippet(docs_fts, -1, '<b>', '</b>', '...', 24) AS hit"
               " FROM docs_fts JOIN docs AS d ON d.doc_rowid = docs_fts.rowid"
               " WHERE docs_fts MATCH ?" % cols)
        params = [phrase]
        if source:
            sql += " AND d.source = ?"
            params.append(source)
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        try:
            cur = conn.execute(sql, params)
            for row in cur.fetchall():
                results.append(to_result(row[:-2], row[-1], round(row[-2], 6)))
        except sqlite3.Error:
            results = []
    if not results:
        like = "%" + query + "%"
        sql = ("SELECT %s FROM docs AS d WHERE (d.title LIKE ? OR d.heading LIKE ?"
               " OR d.heading_path LIKE ? OR d.snippet LIKE ?)" % cols)
        params = [like, like, like, like]
        if source:
            sql += " AND d.source = ?"
            params.append(source)
        sql += " ORDER BY d.doc_rowid LIMIT ?"
        params.append(limit)
        for row in conn.execute(sql, params).fetchall():
            results.append(to_result(row))
    conn.close()
    return results


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def default_root():
    return Path(__file__).resolve().parent.parent


def cmd_crawl(args):
    root = Path(args.root)
    allowlist = load_allowlist(root)
    removals = load_removals(root)
    selected = allowlist["sources"]
    if args.source:
        wanted = set()
        for s in args.source:
            wanted.update(x.strip() for x in s.split(",") if x.strip())
        selected = [c for c in selected if c["id"] in wanted]
    hosts_state = load_hosts_state(root)
    summary = {"sources": {}}
    exit_code = 0
    for cfg in selected:
        sid = cfg["id"]
        write_source_json(root, cfg)
        existing = load_existing_records(root, sid)
        rl = cfg.get("rate_limit") or {}
        base = RealFetcher(timeout=int(rl.get("timeout_seconds", 18)),
                           max_bytes=int(cfg.get("max_response_bytes", 2000000)))
        fetcher = RateLimitedFetcher(base, default_delay=float(rl.get("delay_seconds", 1.0)))
        run_dt = now_utc()
        try:
            result = crawl_source(
                cfg, fetcher, removals=removals, now_fn=now_utc,
                limit_pages=args.limit_pages, hosts_state=hosts_state,
                force_unpause=args.force_unpause)
        except Exception as ex:
            import traceback
            traceback.print_exc()
            summary["sources"][sid] = {"error": str(ex)}
            exit_code = 3
            continue
        merged, diff = merge_records(existing, result["records"])
        ids = [r["id"] for r in merged]
        if len(ids) != len(set(ids)):
            summary["sources"][sid] = {"error": "duplicate record ids"}
            exit_code = 3
            continue
        files, stats = write_shards(root, sid, cfg.get("version", "current"), merged)
        built_at = iso_z(now_utc())
        crawl_info = {"fetched_from": result["fetched_from"],
                      "fetched_to": result["fetched_to"],
                      "requests": result["requests"]}
        man = build_manifest(
            cfg, files, stats, crawl_info, diff, result["counts"],
            result["skipped_counter"], result["failed_counter"],
            result["skipped_items"], result["failed_items"],
            result["stop_reasons"],
            result["skipped_counter"].get("removed_by_removals", 0),
            built_at, built_at, git_head(root),
            noheadings=result["noheadings_fallback"])
        # No-change run: preserve the previous manifest verbatim (timestamps,
        # crawl window, snapshot) so unchanged sources produce no git diff.
        mpath = root / "sources" / sid / "manifest.json"
        if mpath.exists() and diff["added"] == 0 and diff["changed"] == 0 \
                and diff["removed"] == 0:
            try:
                old_man = read_json(mpath)
                old_v = (old_man.get("versions") or [{}])[0]
                new_v = man["versions"][0]
                if old_v.get("counts") == new_v.get("counts") \
                        and old_v.get("skipped") == new_v.get("skipped") \
                        and old_v.get("failed") == new_v.get("failed") \
                        and old_v.get("files") == new_v.get("files"):
                    man = old_man
            except Exception:
                pass
        write_json(mpath, man)
        update_hosts_state(hosts_state, cfg, result, run_dt)
        summary["sources"][sid] = {
            "counts": result["counts"], "accounted": result["accounted"],
            "diff": diff, "stats": stats,
            "skipped": result["skipped_counter"],
            "failed": result["failed_counter"],
            "stopped": result["stopped"],
            "requests": result["requests"],
            "noheadings_fallback": result["noheadings_fallback"],
        }
        if result["counts"]["fetched"] == 0:
            exit_code = 3
    write_catalog(root, allowlist, hosts_state=hosts_state)
    save_hosts_state(root, hosts_state)
    results_dir = root / "results"
    results_dir.mkdir(exist_ok=True)
    (results_dir / "crawl-latest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


def cmd_build(args):
    root = Path(args.root)
    allowlist = load_allowlist(root)
    removals = load_removals(root)
    hosts_state = load_hosts_state(root)
    for cfg in allowlist["sources"]:
        sid = cfg["id"]
        write_source_json(root, cfg)
        mpath = root / "sources" / sid / "manifest.json"
        if not mpath.exists():
            continue
        man = read_json(mpath)
        records = load_existing_records(root, sid)
        kept = [r for r in records
                if not matches_removals(page_key(r["canonical_url"]), removals)]
        removed_by_removals = len(records) - len(kept)
        merged, diff = merge_records(kept, kept)
        if removed_by_removals:
            # count current records removed by removals as removed in diff
            diff = dict(diff)
            diff["removed"] = diff.get("removed", 0) + removed_by_removals
        files, stats = write_shards(root, sid, cfg.get("version", "current"), merged)
        for v in man.get("versions", []):
            v["files"] = files
            old_stats = v.get("stats") or {}
            old_stats.update(stats)
            old_stats["noheadings_fallback"] = old_stats.get("noheadings_fallback", 0)
            v["stats"] = old_stats
            v["snapshot_commit"] = git_head(root)
            if removed_by_removals:
                v["diff"] = diff
        if removed_by_removals:
            man["removals_applied"] = int(man.get("removals_applied", 0)) + removed_by_removals
        write_json(mpath, man)
    write_catalog(root, allowlist, hosts_state=hosts_state)
    print(json.dumps({"built": True}, sort_keys=True))
    return 0


def cmd_heartbeat(args):
    root = Path(args.root)
    allowlist = load_allowlist(root)
    at = iso_z(now_utc())
    for cfg in allowlist["sources"]:
        mpath = root / "sources" / cfg["id"] / "manifest.json"
        if mpath.exists():
            man = read_json(mpath)
            man["updated_at"] = at
            write_json(mpath, man)
    hosts_state = load_hosts_state(root)
    write_catalog(root, allowlist, hosts_state=hosts_state)
    print(json.dumps({"heartbeat_at": at}, sort_keys=True))
    return 0


def cmd_validate(args):
    errors, warnings = validate(Path(args.root))
    print(json.dumps({"ok": not errors, "errors": errors, "warnings": warnings},
                     ensure_ascii=False, indent=2, sort_keys=True))
    return 1 if errors else 0


def cmd_search(args):
    root = Path(args.root)
    records = load_catalog_records(root)
    if not records:
        print(json.dumps({"query": args.query, "results": [],
                          "error": "no_index_records"}, ensure_ascii=False))
        return 1
    results = search_records(records, args.query, limit=args.limit,
                             source=args.source)
    stale = False
    cat_path = root / "catalog.json"
    if cat_path.exists():
        try:
            upd = read_json(cat_path).get("updated_at")
            dt = datetime.strptime(upd, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            stale = (now_utc() - dt).days > 30
        except Exception:
            stale = False
    print(json.dumps({"query": args.query, "results": results, "stale": stale},
                     ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="crawler.py")
    ap.add_argument("--root", default=str(default_root()))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("crawl")
    p.add_argument("--source", action="append",
                   help="source id (repeatable or comma-separated)")
    p.add_argument("--limit-pages", type=int, default=None)
    p.add_argument("--force-unpause", action="store_true")
    p.set_defaults(func=cmd_crawl)

    p = sub.add_parser("build")
    p.set_defaults(func=cmd_build)
    p = sub.add_parser("index")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("validate")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("heartbeat")
    p.set_defaults(func=cmd_heartbeat)

    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--source", default=None)
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=cmd_search)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
