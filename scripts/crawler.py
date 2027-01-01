#!/usr/bin/env python3
"""Vertical-index crawler / builder / validator / local search (stdlib only).

Commands: crawl, build (alias index), validate, search, heartbeat.
See docs/DESIGN.md; implementation notes in SCHEMA.md / docs/IMPLEMENTATION.md.
Determinism: records serialized id-ascending with fixed key order, gzip
mtime=0 level 9; unchanged records (core fields equal) are preserved
byte-identically by merge_records, including fetched_at. Crawling is
host/source-parallel (--workers / $VERTICAL_INDEX_CRAWL_WORKERS,
default min(#sources, 8); 1 = serial): workers crawl independently
and every write/merge then happens single-threaded in source-id
order from one run timestamp, so outputs do not depend on worker
count or scheduling. Per-host delay (>=1 req/s, stricter
Crawl-delay), robots, cooldown and stop rules are unchanged and
enforced across workers by the shared rate limiter.
"""
import argparse
import collections
import concurrent.futures
import copy
import fnmatch
import gzip
import hashlib
import inspect
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from discovery import is_llms_full_url, parse_llms_links, parse_sitemap
from extract import (CHROME_HEADINGS, EMAIL_RE, MAX_HEADING_PATH,
                     SNIPPET_STRATEGIES, collapse_ws, contains_pii,
                     expand_robots_directives, extract, parse_max_snippet,
                     parse_robots_directives, parse_simple_selector,
                     redact_pii, section_snippet)
from extract import trunc as _extract_trunc
from robots9309 import Robots9309
from urlnorm import (display_url, host_of, normalize_host, normalize_url,
                     page_key, url_matches_prefix, with_fragment)

UA = "vertical-index-crawler/0.1 (+https://github.com/toyfer/vertical-index; contact: https://github.com/toyfer/vertical-index/issues)"
UA_TOKEN = "vertical-index-crawler"
SCHEMA_VERSION = 2
SNIPPET_MAX = 240
INDEX_SCHEMA = 2
DEFAULT_BASE_URL = "https://raw.githubusercontent.com/toyfer/vertical-index/main/"
PAGES_BASE_URL = "https://toyfer.github.io/vertical-index/"
MAX_RECORD_BYTES = 4096
SHARD_UNCOMPRESSED_LIMIT = 20 * 1024 * 1024
ITEMS_PER_REASON_CAP = 100

RECORD_FIELDS = ["id", "url", "canonical_url", "title", "heading",
                 "heading_path", "snippet", "lang", "source", "version",
                 "fetched_at", "content_type", "status", "license",
                 "robots_allowed", "noindex", "noarchive", "hash",
                 "page_hash", "lastmod", "snippet_chars", "snippet_strategy",
                 "profile_id", "schema_version"]
PROHIBITED_FIELDS = {"text", "body", "content", "html", "raw", "markdown",
                     "full_text", "paragraphs"}
ALLOWED_SKIPPED = {"robots_disallowed", "robots_unavailable", "noindex",
                   "noarchive", "nosnippet", "allowlist_out", "disallowed_path",
                   "host_stopped", "host_paused", "host_cooldown", "too_large",
                   "not_html", "duplicate", "removed_by_removals",
                   "max_pages_exceeded", "extract_error", "profile_excluded",
                   "max_depth_exceeded", "discovery_cap_exceeded"}
ALLOWED_FAILED = {"http_401", "http_403", "http_429", "http_404", "http_410",
                  "http_5xx", "captcha_challenge", "timeout", "network_error",
                  "too_many_redirects", "extract_error"}
# Retention taxonomy (P0): policy skips delete prior records
# immediately; transient / not-attempted outcomes retain them; a
# 404/410 deletes prior records only after confirmation on a second
# consecutive encounter (two-strike pending-gone, see apply_retention
# and _state/pending-gone.json).
POLICY_SKIP_REASONS = {"robots_disallowed", "noindex", "noarchive",
                       "nosnippet", "removed_by_removals"}
TRANSIENT_SKIP_REASONS = {"robots_unavailable", "host_stopped", "host_paused",
                          "host_cooldown", "max_pages_exceeded", "too_large",
                          "not_html", "extract_error", "duplicate"}
TRANSIENT_FAIL_REASONS = {"http_401", "http_403", "http_429", "http_5xx",
                          "captcha_challenge", "timeout", "network_error",
                          "too_many_redirects", "extract_error"}
GONE_FAIL_REASONS = {"http_404", "http_410"}
# Every manifest version carries a retention{} block (zero/default
# where a run provides no accounting) so consumers see one shape.
DEFAULT_RETENTION = {
    "retained_transient_pages": 0, "retained_transient_sections": 0,
    "retained_not_attempted_pages": 0, "retained_not_attempted_sections": 0,
    "retained_pending_gone_pages": 0, "retained_pending_gone_sections": 0,
    "retained_not_modified_pages": 0, "retained_not_modified_sections": 0,
    "pending_gone_pages": 0,
    "removed_policy_pages": 0, "removed_policy_sections": 0,
    "removed_gone_pages": 0, "removed_gone_sections": 0,
    "partial": False,
    "pii_redacted_records": 0, "chrome_dropped_records": 0,
    "meta_transferred_records": 0,
}
ROBOTS_MAX_BYTES = 500 * 1024
ROBOTS_TTL_MAX_SECONDS = 24 * 3600
# Source-parallel crawling (host-parallel): workers are a *runtime*
# knob only (CLI --workers, else $VERTICAL_INDEX_CRAWL_WORKERS, else
# min(#selected sources, cap)). They are deliberately NOT part of the
# effective profile, so profile_id / schema v2 are unaffected, and
# they never loosen per-host rate limiting (see RateLimitedFetcher).
CRAWL_WORKERS_ENV = "VERTICAL_INDEX_CRAWL_WORKERS"
DEFAULT_CRAWL_WORKERS_CAP = 8
MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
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
# EMAIL_RE is imported from extract (single definition of the pattern).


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
# P1 profiles: global defaults + per-source overrides (schema v2)
#
# An *effective profile* is the normalized merge of (a) built-in /
# allowlist global defaults, (b) a source's legacy budget fields
# (max_pages, max_response_bytes, rate_limit{...}), and (c) the
# source's optional `profile` overrides. `profile_id` is the first
# 32 hex chars of sha256 over the canonical JSON of the effective
# profile; it is recorded in every manifest and every record.
#
# Guardrails (enforced here / in validate()):
# - unknown keys anywhere in defaults/profile are rejected;
# - profiles cannot override robots/noindex/noarchive/nosnippet,
#   allowlist hosts/path-prefix widening, license (unless identical),
#   removals or PII behaviour -- those keys simply do not exist in
#   the profile schema, and metadata.license/version/languages must
#   match (resp. be a subset of) the source entry;
# - numeric caps only tighten vs the global defaults (and vs the
#   source's legacy caps): lower/equal max_pages, attempts, bytes,
#   timeout, redirects, sitemap/llms caps, snippet chars; delay only
#   grows, rps only shrinks; snippet chars never exceed the hard
#   240 cap; sitemap/llms URLs must be on an allowlisted host and
#   llms-full.txt is refused outright (including percent-encoded
#   spellings). Configured seeds/sitemap/llms URLs are https-only
#   (all live sources are https). URL lists inherited from the
#   global *defaults* layer are re-validated against each source's
#   own allowlist when its effective profile is resolved (the
#   defaults layer itself is validated with cfg=None in
#   normalized_defaults, so it cannot know any source's hosts).
# Legacy budget fields, by contrast, are *clamped* to the global
# caps when deriving the effective profile (a fixture delay of 0
# means "unset" -> the global 1s delay); validate() flags a live
# allowlist.json whose legacy values exceed the global caps.
# --------------------------------------------------------------------------
CODE_DEFAULT_PROFILE = {
    "discovery": {
        "seeds": [],
        "sitemap": "auto",
        "sitemap_urls": [],
        "llms_txt": "off",
        "llms_txt_urls": [],
        "follow_links": True,
        "max_depth": 4,
        "sitemap_max_bytes": 5000000,
        "sitemap_max_urls": 2000,
        "sitemap_max_children": 10,
        "llms_max_bytes": 500000,
        "llms_max_links": 500,
    },
    "scope": {
        "hosts": [],
        "path_prefixes": [],
        "include_path_prefixes": [],
        "exclude_path_patterns": [],
        "strip_www": True,
        "trailing_slash": "strip",
    },
    "budget": {
        "max_pages": 70,
        "max_attempts": 280,
        "max_response_bytes": 2000000,
        "timeout_seconds": 18,
        "max_redirects": 5,
        "delay_seconds": 1.0,
        "requests_per_second": 1.0,
    },
    "extraction": {
        "content_selectors": [],
        "exclude_selectors": [],
        "exclude_roles": [],
        "exclude_class_tokens": [],
        "table_mode": "text",
        "snippet_strategy_order": list(SNIPPET_STRATEGIES),
        "snippet_max_chars": SNIPPET_MAX,
    },
    "metadata": {
        "license": None,
        "attribution": "",
        "version": "current",
        "languages": [],
    },
}
_HARD_CAPS = {
    "max_pages": 500,
    "max_attempts": 5000,
    "max_response_bytes": 10000000,
    "timeout_seconds": 60,
    "max_redirects": 10,
    "max_depth": 10,
    "sitemap_max_bytes": 10000000,
    "sitemap_max_urls": 10000,
    "sitemap_max_children": 50,
    "llms_max_bytes": 2000000,
    "llms_max_links": 5000,
}
_PROFILE_SECTIONS = {
    "discovery": {"seeds", "sitemap", "sitemap_urls", "llms_txt",
                  "llms_txt_urls", "follow_links", "max_depth",
                  "sitemap_max_bytes", "sitemap_max_urls",
                  "sitemap_max_children", "llms_max_bytes", "llms_max_links"},
    "scope": {"include_path_prefixes", "exclude_path_patterns",
              "strip_www", "trailing_slash"},
    "budget": {"max_pages", "max_attempts", "max_response_bytes",
               "timeout_seconds", "max_redirects", "delay_seconds",
               "requests_per_second"},
    "extraction": {"content_selectors", "exclude_selectors", "exclude_roles",
                   "exclude_class_tokens", "table_mode",
                   "snippet_strategy_order", "snippet_max_chars"},
    "metadata": {"license", "attribution", "version", "languages", "language"},
}
FORBIDDEN_PROFILE_KEYS = {"robots", "robots_allowed", "noindex", "noarchive",
                          "nosnippet", "nofollow", "hosts", "path_prefixes",
                          "allowlist", "removals", "pii", "license_id"}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _norm_num(v):
    if isinstance(v, float) and float(v).is_integer():
        return int(v)
    return v


def _check_unknown(mapping, allowed, where):
    if not isinstance(mapping, dict):
        raise ValueError("%s: must be an object" % where)
    extra = sorted(set(mapping) - set(allowed))
    if extra:
        raise ValueError("%s: unknown key(s) %s" % (where, ",".join(extra)))


def _str_list(value, where, allow_empty=True):
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError("%s: must be a list of strings" % where)
    if not allow_empty and not value:
        raise ValueError("%s: must not be empty" % where)
    return list(value)


def _dedup_preserve(items):
    out, seen = [], set()
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _validate_url_list(value, where, cfg_hosts_norm=None):
    urls = _str_list(value, where)
    out = []
    for u in urls:
        u = u.strip()
        parts = urlsplit(u)
        # Configured seeds/sitemap/llms URLs are https-only: every
        # live source is https, and a plaintext configured URL would
        # let a network attacker steer discovery fetches.
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise ValueError("%s: not an https URL (https-only for "
                             "configured seeds/sitemap/llms URLs): %r"
                             % (where, u))
        if cfg_hosts_norm is not None and \
                normalize_host(parts.hostname, True) not in cfg_hosts_norm:
            raise ValueError("%s: URL host not in source allowlist: %r"
                             % (where, u))
        out.append(u)
    return _dedup_preserve(out)


def _budget_cap_check(name, value, cap, where, hard=None):
    if not _is_int(value):
        raise ValueError("%s.%s: must be an integer" % (where, name))
    if value < 1:
        raise ValueError("%s.%s: must be >= 1" % (where, name))
    if cap is not None and value > cap:
        raise ValueError("%s.%s=%r exceeds global cap %r (profiles may "
                         "only tighten)" % (where, name, value, cap))
    if hard is not None and value > hard:
        raise ValueError("%s.%s=%r exceeds hard cap %r" % (where, name, value, hard))
    return int(value)


def _validate_profile_partial(raw, cfg, caps, where):
    """Validate one defaults/profile layer and return its normalized
    partial dict. `caps` maps budget/discovery numeric fields to the
    maximum allowed value (global defaults for a profile layer; hard
    caps for the defaults layer). Raises ValueError on any violation."""
    if raw is None:
        return {}
    _check_unknown(raw, set(_PROFILE_SECTIONS), where)
    for key in raw:
        if key in FORBIDDEN_PROFILE_KEYS:
            raise ValueError("%s: %r may not be overridden by a profile"
                             % (where, key))
    cfg_hosts_norm = None
    cfg_prefixes = []
    if cfg:
        cfg_hosts_norm = {normalize_host(h, True) for h in cfg.get("hosts", [])}
        cfg_prefixes = cfg.get("path_prefixes") or ["/"]
    out = {}
    # -- discovery -----------------------------------------------------
    if "discovery" in raw:
        d = raw["discovery"]
        _check_unknown(d, _PROFILE_SECTIONS["discovery"], "%s.discovery" % where)
        dd = {}
        if "seeds" in d:
            seeds = _validate_url_list(d["seeds"], "%s.discovery.seeds" % where,
                                       cfg_hosts_norm)
            if cfg:
                allowed = {page_key(s) for s in cfg.get("seeds", [])}
                for s in seeds:
                    if page_key(s) not in allowed:
                        raise ValueError(
                            "%s.discovery.seeds: %r is not one of the source "
                            "seeds (profiles may only narrow seeds)" % (where, s))
            dd["seeds"] = seeds
        if "sitemap" in d:
            if d["sitemap"] not in ("auto", "off", "urls"):
                raise ValueError("%s.discovery.sitemap: must be auto|off|urls" % where)
            dd["sitemap"] = d["sitemap"]
        if "sitemap_urls" in d:
            dd["sitemap_urls"] = _validate_url_list(
                d["sitemap_urls"], "%s.discovery.sitemap_urls" % where, cfg_hosts_norm)
        if "llms_txt" in d:
            if d["llms_txt"] not in ("off", "links"):
                raise ValueError("%s.discovery.llms_txt: must be off|links" % where)
            dd["llms_txt"] = d["llms_txt"]
        if "llms_txt_urls" in d:
            urls = _validate_url_list(d["llms_txt_urls"],
                                      "%s.discovery.llms_txt_urls" % where,
                                      cfg_hosts_norm)
            for u in urls:
                if is_llms_full_url(u):
                    raise ValueError("%s.discovery.llms_txt_urls: llms-full.txt "
                                     "may never be configured/fetched" % where)
            dd["llms_txt_urls"] = urls
        if "follow_links" in d:
            if not isinstance(d["follow_links"], bool):
                raise ValueError("%s.discovery.follow_links: must be a boolean" % where)
            dd["follow_links"] = d["follow_links"]
        for name in ("max_depth", "sitemap_max_bytes", "sitemap_max_urls",
                     "sitemap_max_children", "llms_max_bytes", "llms_max_links"):
            if name in d:
                dd[name] = _budget_cap_check(
                    name, d[name], caps.get(name), "%s.discovery" % where,
                    hard=_HARD_CAPS.get(name))
        out["discovery"] = dd
    # -- scope ---------------------------------------------------------
    if "scope" in raw:
        s = raw["scope"]
        _check_unknown(s, _PROFILE_SECTIONS["scope"], "%s.scope" % where)
        ss = {}
        if "include_path_prefixes" in s:
            incs = _str_list(s["include_path_prefixes"],
                             "%s.scope.include_path_prefixes" % where)
            for inc in incs:
                if not inc.startswith("/") or len(inc) > 200:
                    raise ValueError("%s.scope.include_path_prefixes: bad "
                                     "prefix %r" % (where, inc))
                if cfg:
                    ok = any(inc == pre.rstrip("/") or inc.startswith(pre)
                             or pre == "/" for pre in cfg_prefixes)
                    # "/" as an include under a narrower allowlist (pre != "/")
                    # would widen scope and must be rejected.
                    if "/" in cfg_prefixes:
                        ok = True
                    elif inc == "/":
                        ok = False
                    if not ok:
                        raise ValueError(
                            "%s.scope.include_path_prefixes: %r widens beyond "
                            "the source path_prefixes (profiles may only "
                            "narrow scope)" % (where, inc))
            ss["include_path_prefixes"] = _dedup_preserve(incs)
        if "exclude_path_patterns" in s:
            pats = _str_list(s["exclude_path_patterns"],
                             "%s.scope.exclude_path_patterns" % where)
            for p in pats:
                if not p or len(p) > 300 or any(c in p for c in " \t\r\n"):
                    raise ValueError("%s.scope.exclude_path_patterns: bad "
                                     "pattern %r" % (where, p))
            ss["exclude_path_patterns"] = sorted(set(pats))
        if "strip_www" in s:
            if not isinstance(s["strip_www"], bool):
                raise ValueError("%s.scope.strip_www: must be a boolean" % where)
            if cfg and cfg.get("strip_www", True) != s["strip_www"]:
                raise ValueError("%s.scope.strip_www may not override the "
                                 "source URL-normalization setting" % where)
            ss["strip_www"] = s["strip_www"]
        if "trailing_slash" in s:
            if s["trailing_slash"] not in ("strip", "keep"):
                raise ValueError("%s.scope.trailing_slash: must be strip|keep" % where)
            if cfg and cfg.get("trailing_slash", "strip") != s["trailing_slash"]:
                raise ValueError("%s.scope.trailing_slash may not override "
                                 "the source setting" % where)
            ss["trailing_slash"] = s["trailing_slash"]
        out["scope"] = ss
    # -- budget --------------------------------------------------------
    if "budget" in raw:
        b = raw["budget"]
        _check_unknown(b, _PROFILE_SECTIONS["budget"], "%s.budget" % where)
        bb = {}
        for name in ("max_pages", "max_attempts", "max_response_bytes",
                     "max_redirects"):
            if name in b:
                bb[name] = _budget_cap_check(
                    name, b[name], caps.get(name), "%s.budget" % where,
                    hard=_HARD_CAPS.get(name))
        if "timeout_seconds" in b:
            tv = b["timeout_seconds"]
            if not _is_num(tv) or tv <= 0:
                raise ValueError("%s.budget.timeout_seconds: must be > 0" % where)
            if caps.get("timeout_seconds") is not None and tv > caps["timeout_seconds"]:
                raise ValueError("%s.budget.timeout_seconds=%r exceeds global "
                                 "cap %r" % (where, tv, caps["timeout_seconds"]))
            if _HARD_CAPS["timeout_seconds"] < tv:
                raise ValueError("%s.budget.timeout_seconds exceeds hard cap" % where)
            bb["timeout_seconds"] = _norm_num(tv)
        if "delay_seconds" in b:
            dv = b["delay_seconds"]
            if not _is_num(dv) or dv < 0:
                raise ValueError("%s.budget.delay_seconds: must be >= 0" % where)
            min_delay = caps.get("delay_seconds") or 0
            if dv < min_delay:
                raise ValueError("%s.budget.delay_seconds=%r is faster than "
                                 "the global minimum %r (profiles may only "
                                 "tighten)" % (where, dv, min_delay))
            bb["delay_seconds"] = float(dv)
        if "requests_per_second" in b:
            rv = b["requests_per_second"]
            if not _is_num(rv) or rv <= 0:
                raise ValueError("%s.budget.requests_per_second: must be > 0" % where)
            if caps.get("requests_per_second") is not None and \
                    rv > caps["requests_per_second"]:
                raise ValueError("%s.budget.requests_per_second=%r exceeds "
                                 "global cap %r" % (where, rv,
                                                    caps["requests_per_second"]))
            bb["requests_per_second"] = float(rv)
        out["budget"] = bb
    # -- extraction ----------------------------------------------------
    if "extraction" in raw:
        e = raw["extraction"]
        _check_unknown(e, _PROFILE_SECTIONS["extraction"], "%s.extraction" % where)
        ee = {}
        for name in ("content_selectors", "exclude_selectors"):
            if name in e:
                sels = _str_list(e[name], "%s.extraction.%s" % (where, name))
                for sel in sels:
                    parse_simple_selector(sel)  # ValueError on unsupported
                ee[name] = _dedup_preserve([s.strip() for s in sels])
        if "exclude_roles" in e:
            roles = _str_list(e["exclude_roles"], "%s.extraction.exclude_roles" % where)
            ee["exclude_roles"] = sorted({r.strip().lower() for r in roles if r.strip()})
        if "exclude_class_tokens" in e:
            toks = _str_list(e["exclude_class_tokens"],
                             "%s.extraction.exclude_class_tokens" % where)
            ee["exclude_class_tokens"] = sorted(
                {t.strip().lower() for t in toks if t.strip()})
        if "table_mode" in e:
            if e["table_mode"] not in ("text", "skip"):
                raise ValueError("%s.extraction.table_mode: must be text|skip" % where)
            ee["table_mode"] = e["table_mode"]
        if "snippet_strategy_order" in e:
            order = _str_list(e["snippet_strategy_order"],
                              "%s.extraction.snippet_strategy_order" % where,
                              allow_empty=False)
            if len(set(order)) != len(order) or \
                    any(o not in SNIPPET_STRATEGIES for o in order):
                raise ValueError("%s.extraction.snippet_strategy_order: must "
                                 "be a duplicate-free subset of %s"
                                 % (where, list(SNIPPET_STRATEGIES)))
            ee["snippet_strategy_order"] = list(order)
        if "snippet_max_chars" in e:
            mv = e["snippet_max_chars"]
            if not _is_int(mv) or mv < 1:
                raise ValueError("%s.extraction.snippet_max_chars: must be "
                                 "a positive integer" % where)
            if mv > SNIPPET_MAX:
                raise ValueError("%s.extraction.snippet_max_chars=%d exceeds "
                                 "the hard %d cap" % (where, mv, SNIPPET_MAX))
            cap = (caps.get("extraction") or {}).get("snippet_max_chars") \
                if isinstance(caps.get("extraction"), dict) else None
            if where != "defaults" and cap is not None and mv > cap:
                raise ValueError("%s.extraction.snippet_max_chars=%d exceeds "
                                 "global cap %d" % (where, mv, cap))
            ee["snippet_max_chars"] = int(mv)
        out["extraction"] = ee
    # -- metadata ------------------------------------------------------
    if "metadata" in raw:
        md = raw["metadata"]
        _check_unknown(md, _PROFILE_SECTIONS["metadata"], "%s.metadata" % where)
        mm = {}
        if cfg is None and any(k in md for k in ("license", "attribution", "version")):
            raise ValueError("%s.metadata: license/attribution/version are "
                             "per-source and may not appear in global defaults"
                             % where)
        if "license" in md:
            lic = md["license"]
            _check_unknown(lic, {"id", "url", "attribution"},
                           "%s.metadata.license" % where)
            if cfg and lic != cfg.get("license"):
                raise ValueError("%s.metadata.license may not override the "
                                 "source license" % where)
            mm["license"] = copy.deepcopy(lic)
        if "attribution" in md:
            if cfg and md["attribution"] != (cfg.get("license") or {}).get("attribution"):
                raise ValueError("%s.metadata.attribution may not override "
                                 "the source attribution" % where)
            mm["attribution"] = md["attribution"]
        if "version" in md:
            if cfg and md["version"] != cfg.get("version", "current"):
                raise ValueError("%s.metadata.version may not override the "
                                 "source version" % where)
            mm["version"] = md["version"]
        langs = None
        if "languages" in md:
            langs = _str_list(md["languages"], "%s.metadata.languages" % where)
            if cfg and not set(langs) <= set(cfg.get("languages", [])):
                raise ValueError("%s.metadata.languages must be a subset of "
                                 "the source languages" % where)
        if "language" in md:
            one = md["language"]
            if not isinstance(one, str) or not one:
                raise ValueError("%s.metadata.language: must be a string" % where)
            if cfg and one not in cfg.get("languages", []):
                raise ValueError("%s.metadata.language must be one of the "
                                 "source languages" % where)
            langs = [one] if langs is None else langs
            if one not in langs:
                langs = list(langs) + [one]
        if langs is not None:
            mm["languages"] = list(langs)
        out["metadata"] = mm
    return out


def _defaults_caps(defaults_eff):
    caps = {}
    caps.update(defaults_eff.get("budget") or {})
    caps.update(defaults_eff.get("discovery") or {})
    caps["extraction"] = defaults_eff.get("extraction") or {}
    return caps


def normalized_defaults(defaults_raw=None):
    """Built-in defaults merged with an allowlist `defaults` layer
    (validated against the hard caps)."""
    eff = copy.deepcopy(CODE_DEFAULT_PROFILE)
    if defaults_raw:
        partial = _validate_profile_partial(defaults_raw, None, {}, "defaults")
        for section, values in partial.items():
            if section == "metadata":
                for k, v in values.items():
                    if k == "languages":
                        eff["metadata"]["languages"] = v
                continue
            eff[section].update(values)
    return eff


def _legacy_budget(cfg):
    rl = cfg.get("rate_limit") or {}
    leg = {}
    if _is_int(cfg.get("max_pages")):
        leg["max_pages"] = cfg["max_pages"]
    ma = cfg.get("max_attempts") or rl.get("max_attempts")
    if _is_int(ma):
        leg["max_attempts"] = ma
    if _is_int(cfg.get("max_response_bytes")):
        leg["max_response_bytes"] = cfg["max_response_bytes"]
    if _is_num(rl.get("timeout_seconds")):
        leg["timeout_seconds"] = rl["timeout_seconds"]
    if _is_int(rl.get("max_redirects")):
        leg["max_redirects"] = rl["max_redirects"]
    if _is_num(rl.get("delay_seconds")):
        leg["delay_seconds"] = rl["delay_seconds"]
    if _is_num(rl.get("requests_per_second")):
        leg["requests_per_second"] = rl["requests_per_second"]
    return leg


def legacy_guardrail_errors(cfg, defaults_eff):
    """Live-file checks on legacy budget fields (effective derivation
    clamps them; validate() surfaces them as errors). A legacy delay
    of 0 is the historical fixture spelling of 'unset' and is exempt
    (the effective delay then falls back to the global minimum)."""
    errs = []
    b = defaults_eff.get("budget") or {}
    leg = _legacy_budget(cfg)
    for name in ("max_pages", "max_attempts", "max_response_bytes",
                 "timeout_seconds", "max_redirects", "requests_per_second"):
        if name in leg and _is_num(b.get(name)) and leg[name] > b[name]:
            errs.append("legacy %s=%r exceeds global cap %r" % (name, leg[name], b[name]))
    if leg.get("delay_seconds") and _is_num(b.get("delay_seconds")) and \
            leg["delay_seconds"] < b["delay_seconds"]:
        errs.append("legacy delay_seconds=%r is faster than the global "
                    "minimum %r" % (leg["delay_seconds"], b["delay_seconds"]))
    return errs


def _validate_effective_discovery_urls(cfg, eff_discovery):
    """Per-source re-validation of the effective discovery URL lists
    (seeds/sitemap_urls/llms_txt_urls) at profile-resolution time.

    The global defaults layer is validated with cfg=None (see
    normalized_defaults), so URL lists it carries skip host checks
    there; profile-layer lists were already host-checked against
    this cfg. Re-checking the merged lists against this source's
    allowlist hosts (https-only, llms-full refused incl. encoded
    spellings) closes that hole for every entry point that resolves
    an effective profile: effective_profile(), crawl_source() and
    validate(). Seeds inherited from defaults are host-checked
    here; profile-layer seeds additionally had to be a subset of
    the source seeds in _validate_profile_partial. Legacy
    cfg['seeds'] fallback is applied later and is not checked here
    (it is the source entry itself, still classified allowlist/
    path-prefix at enqueue time)."""
    hosts_norm = {normalize_host(h, True) for h in cfg.get("hosts", [])}
    for field in ("seeds", "sitemap_urls", "llms_txt_urls"):
        urls = eff_discovery.get(field) or []
        checked = _validate_url_list(
            list(urls), "effective.discovery.%s" % field, hosts_norm)
        if field == "llms_txt_urls":
            for u in checked:
                if is_llms_full_url(u):
                    raise ValueError(
                        "effective.discovery.llms_txt_urls: llms-full.txt "
                        "may never be configured/fetched: %r" % u)


def effective_profile(cfg, allowlist=None, defaults=None):
    """Normalized effective profile for one source cfg (see the
    section banner above). Raises ValueError on guardrail violations
    in the cfg's `profile` (or an allowlist `defaults` layer).
    `defaults` is a raw partial profile layer, a full allowlist
    dict, or None (built-in defaults / the allowlist's own layer)."""
    if defaults is None:
        defaults_eff = _defaults_for(allowlist, None)
    elif isinstance(defaults, dict) and "sources" in defaults:
        defaults_eff = normalized_defaults(defaults.get("defaults"))
    else:
        defaults_eff = normalized_defaults(defaults)
    return _effective_with_defaults(cfg, defaults_eff)


def _effective_with_defaults(cfg, defaults):
    eff = copy.deepcopy(defaults)
    leg = _legacy_budget(cfg)
    db = defaults.get("budget") or {}
    # Legacy layer: clamp to global caps (never loosen).
    if "max_pages" in leg:
        eff["budget"]["max_pages"] = max(1, min(leg["max_pages"], db.get("max_pages", 10 ** 9)))
    if "max_attempts" in leg:
        eff["budget"]["max_attempts"] = max(1, min(leg["max_attempts"], db.get("max_attempts", 10 ** 9)))
    if "max_response_bytes" in leg:
        eff["budget"]["max_response_bytes"] = max(1, min(leg["max_response_bytes"], db.get("max_response_bytes", 10 ** 9)))
    if "timeout_seconds" in leg:
        eff["budget"]["timeout_seconds"] = _norm_num(min(leg["timeout_seconds"], db.get("timeout_seconds", 10 ** 9)))
    if "max_redirects" in leg:
        eff["budget"]["max_redirects"] = max(0, min(leg["max_redirects"], db.get("max_redirects", 10 ** 9)))
    if "delay_seconds" in leg:
        eff["budget"]["delay_seconds"] = float(max(leg["delay_seconds"] or 0, db.get("delay_seconds", 0)))
    if "requests_per_second" in leg and leg["requests_per_second"] > 0:
        eff["budget"]["requests_per_second"] = float(min(leg["requests_per_second"], db.get("requests_per_second", 10 ** 9)))
    # Profile caps: global defaults further tightened by legacy values.
    caps = _defaults_caps(defaults)
    for name in ("max_pages", "max_attempts", "max_response_bytes",
                 "max_redirects", "timeout_seconds"):
        if name in leg and _is_num(caps.get(name)):
            caps[name] = min(caps[name], leg[name]) if name != "timeout_seconds" else min(caps[name], leg[name])
    if "delay_seconds" in leg:
        caps["delay_seconds"] = max(caps.get("delay_seconds") or 0, leg["delay_seconds"] or 0)
    if "requests_per_second" in leg and leg["requests_per_second"] > 0:
        caps["requests_per_second"] = min(caps.get("requests_per_second", 10 ** 9),
                                           leg["requests_per_second"])
    partial = _validate_profile_partial(cfg.get("profile") or {}, cfg, caps, "profile")
    for section, values in partial.items():
        if section == "metadata":
            for k, v in values.items():
                if k == "languages":
                    eff["metadata"]["languages"] = v
            continue
        eff[section].update(values)
    # Effective attempts are additionally bounded by 4x fetched pages
    # (P0 budget semantics), independent of which layer set them.
    eff["budget"]["max_attempts"] = min(
        int(eff["budget"]["max_attempts"]), 4 * int(eff["budget"]["max_pages"]))
    delay = float(eff["budget"].get("delay_seconds") or 0)
    if delay > 0:
        eff["budget"]["requests_per_second"] = round(
            min(float(eff["budget"].get("requests_per_second") or 1.0), 1.0 / delay), 6)
    # Scope / metadata canonical fields come from the source entry.
    eff["scope"]["hosts"] = _dedup_preserve(list(cfg.get("hosts", [])))
    eff["scope"]["path_prefixes"] = list(cfg.get("path_prefixes") or ["/"])
    if not eff["scope"].get("include_path_prefixes"):
        eff["scope"]["include_path_prefixes"] = list(eff["scope"]["path_prefixes"])
    eff["scope"]["strip_www"] = bool(cfg.get("strip_www", True))
    eff["scope"]["trailing_slash"] = cfg.get("trailing_slash", "strip")
    # Defaults-layer URLs were validated with cfg=None: re-validate
    # the merged discovery lists against *this* source's allowlist
    # before the legacy cfg-seeds fallback below is applied.
    _validate_effective_discovery_urls(cfg, eff["discovery"])
    seeds = eff["discovery"].get("seeds") or list(cfg.get("seeds", []))
    eff["discovery"]["seeds"] = _dedup_preserve(
        [normalize_url(s, strip_www=False) for s in seeds if s])
    eff["metadata"]["license"] = copy.deepcopy(cfg.get("license"))
    eff["metadata"]["attribution"] = (cfg.get("license") or {}).get("attribution", "")
    eff["metadata"]["version"] = cfg.get("version", "current")
    if not eff["metadata"].get("languages"):
        eff["metadata"]["languages"] = list(cfg.get("languages", []))
    return eff


def compute_profile_id(eff):
    canon = json.dumps(eff, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"))
    return sha256_hex(canon)[:32]


def profile_and_id(cfg, allowlist=None, defaults=None):
    eff = effective_profile(cfg, allowlist=allowlist, defaults=defaults)
    return eff, compute_profile_id(eff)


def _defaults_for(allowlist, defaults):
    if defaults is not None:
        return defaults
    if isinstance(allowlist, dict):
        return normalized_defaults(allowlist.get("defaults"))
    return normalized_defaults(None)


def resolve_distribution(allowlist=None, environ=None):
    """Distribution resolution order (builder side; see SCHEMA.md for
    the reader side): VERTICAL_INDEX_BASE_URL environment override,
    then allowlist distribution.base_url, then the built-in Pages
    primary. `mirrors` always lists the resolved base_url first,
    then configured mirrors, then the well-known Pages/raw pair,
    deduplicated, each with a trailing slash."""
    env = os.environ if environ is None else environ
    cfg_dist = {}
    if isinstance(allowlist, dict):
        cfg_dist = allowlist.get("distribution") or {}
    base = (env.get("VERTICAL_INDEX_BASE_URL") or "").strip() \
        or cfg_dist.get("base_url") or PAGES_BASE_URL
    if not base.endswith("/"):
        base += "/"
    mirrors = []
    for m in [base] + list(cfg_dist.get("mirrors") or []) + \
            [PAGES_BASE_URL, DEFAULT_BASE_URL]:
        m = str(m).strip()
        if not m:
            continue
        if not m.endswith("/"):
            m += "/"
        if m not in mirrors:
            mirrors.append(m)
    return {"base_url": base, "mirrors": mirrors}


def migrate_records(records, eff, profile_id):
    """Stamp stored records onto schema v2 (profile_id + snippet cap
    of their source's effective extraction profile). Returns
    (records_sorted, changed_count). Idempotent."""
    max_chars = int(((eff or {}).get("extraction") or {}).get(
        "snippet_max_chars") or SNIPPET_MAX)
    max_chars = min(max_chars, SNIPPET_MAX)
    out, changed = [], 0
    for rec in records:
        new = ordered_record(dict(rec))
        before = record_line(new)
        new["profile_id"] = profile_id
        new["schema_version"] = SCHEMA_VERSION
        if len(new.get("snippet") or "") > max_chars:
            new["snippet"] = (new.get("snippet") or "")[:max_chars]
            new["snippet_chars"] = len(new["snippet"])
        if record_line(new) != before:
            changed += 1
        out.append(new)
    out.sort(key=lambda r: r["id"])
    return out, changed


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow redirects in the transport: the crawler follows
    them manually (cap 5, robots-checked at every hop, and for
    robots.txt itself with final-URL verification). Returning None
    makes urllib raise HTTPError carrying the 3xx status/headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RealFetcher:
    def __init__(self, timeout=18, max_bytes=2000000, ua=UA):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.ua = ua
        self._opener = urllib.request.build_opener(_NoRedirect)

    def fetch(self, url, max_bytes=None, headers=None):
        # max_bytes optionally bounds this read (transport-level, not
        # just post-fetch): at most max_bytes+1 bytes are read so an
        # over-cap body is detectable without buffering it whole.
        # `headers` carries conditional-GET validators
        # (If-None-Match / If-Modified-Since) when known.
        limit = self.max_bytes if max_bytes is None else int(max_bytes)
        req_headers = {"User-Agent": self.ua,
                       "Accept": "text/html,application/xhtml+xml"}
        for k, v in (headers or {}).items():
            if v:
                req_headers[str(k)] = str(v)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read(limit + 1)
                return FetchResult(status=resp.status, final_url=resp.geturl(),
                                   headers=dict(resp.headers.items()), body=body)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(min(limit + 1, 200001))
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


def resolve_crawl_workers(requested=None, n_sources=1, environ=None,
                          cap=DEFAULT_CRAWL_WORKERS_CAP):
    """Effective source-parallel worker count (>=1).

    Order: explicit `requested` (CLI --workers) > env
    $VERTICAL_INDEX_CRAWL_WORKERS > min(n_sources, cap). The result is
    clamped to [1, max(1, n_sources)] so extra threads are never
    spawned for sources that were not selected. This is a runtime
    knob only: it is not part of any effective profile, so it cannot
    change profile_id, budgets, or rate limits."""
    n = max(1, int(n_sources or 1))
    raw = requested
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        env = os.environ if environ is None else environ
        raw = env.get(CRAWL_WORKERS_ENV) if hasattr(env, "get") else None
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return max(1, min(n, int(cap)))
    if isinstance(raw, bool):
        raise ValueError("workers must be a positive integer, got %r" % (raw,))
    try:
        value = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        raise ValueError("workers must be a positive integer, got %r" % (raw,))
    if isinstance(raw, float) and not float(raw).is_integer():
        raise ValueError("workers must be a positive integer, got %r" % (raw,))
    if value < 1:
        raise ValueError("workers must be >= 1, got %r" % (raw,))
    return max(1, min(value, n))


class _HostRateState:
    """Thread-safe per-host reservation state shared by every
    RateLimitedFetcher in one crawl run. Reservation (compute the
    scheduled start under the lock, sleep outside it) guarantees
    consecutive fetch *starts* to the same exact hostname are spaced
    by at least the effective delay, no matter how many source
    workers race, while different hosts never block each other.
    The per-host delay ratchets up to the maximum of every fetcher's
    default_delay and every robots Crawl-delay seen for that host,
    so a low-delay source sharing a host cannot undercut a
    high-delay one (and vice versa the first reservation made with
    the larger delay sets the spacing for later ones)."""

    def __init__(self, clock=time.monotonic, sleep_fn=time.sleep):
        self.clock = clock
        self.sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last = {}    # host -> scheduled start (clock seconds)
        self._delays = {}  # host -> effective minimum delay
        self._fetch_locks = {}  # host -> in-flight lock (DESIGN: <=1 conn/host)

    def fetch_lock(self, host):
        h = (host or "").lower()
        with self._lock:
            lock = self._fetch_locks.get(h)
            if lock is None:
                lock = threading.Lock()
                self._fetch_locks[h] = lock
            return lock

    def set_delay(self, hostname, delay):
        h = (hostname or "").lower()
        with self._lock:
            cur = self._delays.get(h, 0.0)
            self._delays[h] = max(cur, float(delay))

    def reserve(self, host, default_delay=0.0):
        """Reserve the next fetch slot for `host`; returns seconds
        the caller must sleep before fetching (0 = go now)."""
        h = (host or "").lower()
        with self._lock:
            delay = max(float(default_delay or 0.0),
                        float(self._delays.get(h, 0.0)))
            self._delays[h] = delay
            now = float(self.clock())
            last = self._last.get(h)
            if last is None or delay <= 0:
                self._last[h] = now
                return 0.0
            scheduled = max(now, float(last) + delay)
            self._last[h] = scheduled
            return max(0.0, scheduled - now)


class RateLimitedFetcher:
    """Per-host minimum delay (exact hostname). Delay can be raised after
    robots.txt (Crawl-delay) via set_delay. Thread-safe: pass one
    shared `_HostRateState` as `host_state` to the fetchers of all
    parallel source workers so the >=1 req/s/host (or stricter
    Crawl-delay) invariant holds across workers, not just within a
    source. Without `host_state` each instance owns its state, which
    is the historical single-threaded behaviour."""

    def __init__(self, base, default_delay=1.0, sleep_fn=time.sleep,
                 clock=time.monotonic, host_state=None):
        self.base = base
        self.default_delay = default_delay
        self.sleep_fn = sleep_fn
        self.clock = clock
        if host_state is None:
            host_state = _HostRateState(clock=clock, sleep_fn=sleep_fn)
        self.host_state = host_state
        # Backward-compatible views onto the shared state.
        self._last = host_state._last
        self._delays = host_state._delays

    def set_delay(self, hostname, delay):
        self.host_state.set_delay(hostname, delay)

    def fetch(self, url, max_bytes=None, headers=None):
        host = (urlsplit(url).hostname or "").lower()
        # One in-flight fetch per exact host across all workers,
        # with the >=delay spacing between starts enforced by the
        # reservation inside the lock. Different hosts proceed in
        # parallel; a single-threaded caller sees no change.
        with self.host_state.fetch_lock(host):
            wait = self.host_state.reserve(host, self.default_delay)
            if wait > 0:
                self.sleep_fn(wait)
            return _fetch(self.base, url, max_bytes=max_bytes, headers=headers)


def _fetch(fetcher, url, max_bytes=None, headers=None):
    """Call fetcher.fetch passing only the optional kwargs it
    accepts (max_bytes transport bound, conditional-GET headers).
    Plain test fakes with a bare fetch(url) keep working unchanged;
    callers enforce the byte cap on the returned body regardless."""
    try:
        sig = inspect.signature(fetcher.fetch)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD
                         for p in params.values())
        accepts_max = "max_bytes" in params or has_var_kw
        accepts_headers = "headers" in params or has_var_kw
    except (TypeError, ValueError):
        accepts_max = accepts_headers = False
    kwargs = {}
    if accepts_max and max_bytes is not None:
        kwargs["max_bytes"] = int(max_bytes)
    if accepts_headers and headers:
        kwargs["headers"] = dict(headers)
    return fetcher.fetch(url, **kwargs)


def _fetch_with_limit(fetcher, url, max_bytes):
    """Backward-compatible alias (transport-level bound when the
    fetcher supports it)."""
    return _fetch(fetcher, url, max_bytes=max_bytes)


def robots_can_fetch(parser, token, url, raw_url=None):
    """Crawl-level robots check on the normalized display URL plus,
    when known, the raw (pre-normalization) URL, plus the
    trailing-slash variant of the display path. URL normalization
    strips trailing slashes, so `Disallow: /x/` would otherwise be
    bypassed by fetching /x (which typically redirects to /x/ and
    is stored under the stripped form). This conservative check
    blocks when any candidate is disallowed; the RFC 9309 parser
    itself (Robots9309.can_fetch) stays prefix-exact."""
    candidates = [url]
    if raw_url and raw_url != url:
        candidates.append(raw_url)
    parts = urlsplit(url)
    if parts.path and not parts.path.endswith("/"):
        candidates.append(urlunsplit(
            (parts.scheme, parts.netloc, parts.path + "/", parts.query, "")))
    return all(parser.can_fetch(token, c) for c in candidates)


def parse_retry_after(value, now_dt=None):
    """Parse a Retry-After header (delay-seconds or HTTP-date) to an
    aware UTC datetime, or None if absent/unparseable."""
    if not value:
        return None
    v = str(value).strip()
    if v.isdigit():
        base = now_dt or now_utc()
        return base + timedelta(seconds=int(v))
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(v)
    except Exception:
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_cache_control_max_age(value):
    if not value:
        return None
    m = re.search(r"max-age\s*=\s*(\d+)", str(value), re.I)
    return int(m.group(1)) if m else None


def robots_ttl_seconds(headers):
    """RFC 9309 SHOULD: at most 24h; respect a shorter Cache-Control
    max-age when the server sends one."""
    max_age = parse_cache_control_max_age((headers or {}).get("cache-control"))
    if max_age is None:
        return ROBOTS_TTL_MAX_SECONDS
    return max(0, min(ROBOTS_TTL_MAX_SECONDS, int(max_age)))


def _robots_rules_from_parser(parser):
    groups = []
    for g in getattr(parser, "groups", []) or []:
        groups.append({
            "agents": list(g.agents),
            "rules": [{"allow": bool(r.allow), "pattern": r.pattern}
                      for r in g.rules],
            "crawl_delay": g.crawl_delay,
        })
    return {"groups": groups, "sitemaps": list(getattr(parser, "sitemaps", []) or [])}


def _parser_from_rules(rules):
    if not rules:
        return Robots9309.parse("")
    lines = []
    for g in rules.get("groups", []):
        for a in g.get("agents", []):
            lines.append("User-agent: %s" % a)
        for r in g.get("rules", []):
            lines.append("%s: %s" % ("Allow" if r.get("allow") else "Disallow",
                                     r.get("pattern", "")))
        if g.get("crawl_delay") is not None:
            lines.append("Crawl-delay: %s" % g["crawl_delay"])
        lines.append("")
    for s in rules.get("sitemaps", []):
        lines.append("Sitemap: %s" % s)
    return Robots9309.parse("\n".join(lines))


def _parse_iso_z(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except Exception:
        return None


def fetch_robots(base_url, fetcher, now_dt=None, cached=None):
    """RFC9309 fail-closed robots fetch. Returns dict with available, parser,
    http_status, sha256, policy, crawl_delay, requests_made, ttl_seconds,
    expires_at (ISO or None), rules (structured cache form), retry_after_dt.

    Redirects are followed manually (cap 5, loop-safe) and the final
    URL's host must match the requested host (www-insensitive);
    responses over 500 KiB fail closed, with the transport read
    itself bounded to 500 KiB + 1 byte (see _fetch_with_limit).
    Only an explicit final
    200-parseable / 404 / 410 proceeds; everything else fails closed.
    When `cached` (a _state/hosts.json robots entry) is still within
    its TTL and carries structured rules, it is reused with no fetch.
    """
    host = urlsplit(base_url).hostname or ""
    robots_url = "https://%s/robots.txt" % host
    now_dt = now_dt or now_utc()
    info = {"available": False, "parser": None, "http_status": None,
            "sha256": None, "policy": "unavailable", "crawl_delay": None,
            "requests_made": 0, "url": robots_url, "ttl_seconds": None,
            "expires_at": None, "fetched_at": None, "rules": None,
            "retry_after_dt": None, "cached": False}
    if cached and cached.get("rules") is not None:
        ttl = cached.get("ttl_seconds")
        if ttl is None and cached.get("ttl_hours") is not None:
            ttl = int(float(cached["ttl_hours"]) * 3600)
        expires = _parse_iso_z(cached.get("expires_at"))
        fetched_at = _parse_iso_z(cached.get("fetched_at"))
        if expires is None and fetched_at is not None and ttl is not None:
            expires = fetched_at + timedelta(seconds=int(ttl))
        if expires is not None and now_dt < expires and cached.get("policy") == "allowed":
            parser = _parser_from_rules(cached.get("rules"))
            info.update(available=True, parser=parser, policy="allowed",
                        http_status=cached.get("http_status"),
                        sha256=cached.get("sha256"),
                        crawl_delay=parser.crawl_delay(UA_TOKEN),
                        ttl_seconds=int(ttl) if ttl is not None else ROBOTS_TTL_MAX_SECONDS,
                        expires_at=iso_z(expires),
                        fetched_at=cached.get("fetched_at"),
                        rules=cached.get("rules"), cached=True)
            return info
    url = robots_url
    visited = {url}
    res = None
    redirects = 0
    while True:
        res = _fetch_with_limit(fetcher, url, ROBOTS_MAX_BYTES)
        if len(res.body) > ROBOTS_MAX_BYTES + 1:
            # Fetcher without a transport bound: truncate before any
            # further processing so at most cap+1 bytes are retained.
            res.body = res.body[:ROBOTS_MAX_BYTES + 1]
        info["requests_made"] += 1
        if res.error:
            info["http_status"] = res.status
            info["sha256"] = sha256_hex(res.body)
            return info
        if res.status in REDIRECT_STATUSES and res.headers.get("location"):
            if redirects >= MAX_REDIRECTS:
                info["http_status"] = res.status
                return info
            next_url = urljoin(res.final_url or url, res.headers["location"])
            if normalize_host(urlsplit(next_url).hostname or "", True) != \
                    normalize_host(host, True):
                info["http_status"] = res.status
                return info  # final host must be the robots host
            if next_url in visited:
                info["http_status"] = res.status
                return info  # redirect loop
            visited.add(next_url)
            redirects += 1
            url = next_url
            continue
        break
    info["http_status"] = res.status
    info["sha256"] = sha256_hex(res.body)
    retry_dt = parse_retry_after(res.headers.get("retry-after"), now_dt)
    if retry_dt is not None:
        info["retry_after_dt"] = retry_dt
    final_host = normalize_host(urlsplit(res.final_url or url).hostname or "", True)
    if final_host != normalize_host(host, True):
        return info
    ttl = robots_ttl_seconds(res.headers)
    info["ttl_seconds"] = ttl
    info["fetched_at"] = iso_z(now_dt)
    info["expires_at"] = iso_z(now_dt + timedelta(seconds=ttl))
    if len(res.body) > ROBOTS_MAX_BYTES:
        return info
    clen = res.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > ROBOTS_MAX_BYTES:
        return info
    if res.status == 200:
        if b"\x00" in res.body[:4096]:
            return info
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
                    crawl_delay=parser.crawl_delay(UA_TOKEN),
                    rules=_robots_rules_from_parser(parser))
        return info
    if res.status in (404, 410):
        parser = Robots9309.parse("")
        info.update(available=True, parser=parser, policy="allowed",
                    rules=_robots_rules_from_parser(parser))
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
                  fetched_at, status, content_type, lastmod,
                  effective=None, profile_id=None, snippet_max_override=None):
    source_id = cfg["id"]
    version = cfg.get("version", "current")
    if effective is None or profile_id is None:
        eff_calc, pid_calc = profile_and_id(cfg)
        if effective is None:
            effective = eff_calc
        if profile_id is None:
            profile_id = pid_calc
    extr_cfg = effective.get("extraction") or {}
    snippet_max = min(int(extr_cfg.get("snippet_max_chars") or SNIPPET_MAX),
                      SNIPPET_MAX)
    if snippet_max_override is not None:
        # Per-page max-snippet directive (S1): may only tighten the
        # profile cap, never raise it past the 240 hard cap.
        snippet_max = min(snippet_max, max(0, int(snippet_max_override)))
    strategy_order = extr_cfg.get("snippet_strategy_order") or None
    title = _extract_trunc(redact_pii(extraction["title"]), 300)
    page_hash = sha256_hex(redact_pii(extraction["whole_text"]))
    license_obj = {"id": cfg["license"]["id"], "url": cfg["license"]["url"],
                   "attribution": cfg["license"]["attribution"]}
    lang = extraction.get("lang") or cfg.get("languages", [""])[0]
    seen_paths = collections.Counter()
    records = []
    meta_desc = extraction.get("meta_description") or ""
    for idx, sec in enumerate(extraction["sections"]):
        path = list(sec.heading_path) if sec.heading_path else [sec.heading or title]
        path = [trunc_h(redact_pii(p)) for p in path][:MAX_HEADING_PATH] or [title]
        heading = trunc_h(redact_pii(sec.heading or path[-1]))
        key = (canonical_key, tuple(path))
        seen_paths[key] += 1
        rid = make_record_id(source_id, canonical_key, path, seen_paths[key])
        snippet, strategy = section_snippet(sec, idx == 0, meta_desc,
                                            strategy_order=strategy_order,
                                            max_chars=snippet_max)
        snippet = redact_pii(snippet)[:snippet_max]
        sec_hash = sha256_hex(collapse_ws(redact_pii(sec.heading + " " + sec.prose())))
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
            "profile_id": profile_id,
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


def _is_chrome_record(rec):
    return (rec.get("heading") or "").strip().lower() in CHROME_HEADINGS


# Snippets extracted from page *text* can legitimately discuss code
# such as `<div id="error-content">`; validate_record flags that
# attribute-bearing shape as HTML residue, so the publish-time
# cleaning pass drops the leading "<" of exactly those shapes
# (found live on MDN, 2026-12-31 verification run). Benign mentions
# (`<link>`, ABNF `<...>`) are untouched.
_TAG_SHAPE_RE = re.compile(r"</?(?=[a-zA-Z][^>]*\s(?:class|id|href|src)=)")


def _neutralize_tag_snippet(text):
    return _TAG_SHAPE_RE.sub("", text or "")


def clean_records(records):
    """Deterministic publish-time cleaning of stored records:
    (a) redact email/contact patterns from title/heading/heading_path/
    snippet (recomputing ids when heading_path changes);
    (b) drop Sphinx chrome-heading records (Navigation / Next topic /
    Previous topic / This page);
    (c) transfer a meta_description snippet that was attached to a
    dropped chrome record to the intended first content section of
    the same page (top-level section with the longest common prefix
    with the snippet; deterministic id tie-break).
    Idempotent. Returns (cleaned_sorted, info)."""
    info = {"pii_redacted_records": 0, "chrome_dropped_records": 0,
            "meta_transferred_records": 0}
    meta_by_canonical = {}
    kept = []
    for rec in records:
        rec = ordered_record(dict(rec))
        if _is_chrome_record(rec):
            info["chrome_dropped_records"] += 1
            if rec.get("snippet_strategy") == "meta_description" and rec.get("snippet"):
                meta_by_canonical.setdefault(rec.get("canonical_url"), rec["snippet"])
            continue
        kept.append(rec)
    # PII redaction pass (ids recomputed only if heading_path changes)
    redacted = []
    for rec in kept:
        orig_path = list(rec.get("heading_path") or [])
        new = dict(rec)
        new["title"] = _extract_trunc(redact_pii(new.get("title") or ""), 300)
        new["heading"] = _extract_trunc(redact_pii(new.get("heading") or ""), 120)
        new["heading_path"] = [_extract_trunc(redact_pii(p), 120)
                                for p in orig_path][:MAX_HEADING_PATH]
        new["snippet"] = _neutralize_tag_snippet(
            redact_pii(new.get("snippet") or ""))[:SNIPPET_MAX]
        new["snippet_chars"] = len(new["snippet"])
        if (new["title"] != rec.get("title") or new["heading"] != rec.get("heading")
                or new["heading_path"] != orig_path
                or new["snippet"] != rec.get("snippet")):
            info["pii_redacted_records"] += 1
        new["_orig_path"] = orig_path
        redacted.append(new)
    # Recompute ids for records whose heading_path changed, keeping
    # occurrence numbering deterministic (input is id-sorted).
    counters = collections.Counter()
    for rec in sorted(redacted, key=lambda r: r["id"]):
        counters[(rec.get("source"), rec.get("canonical_url"),
                  tuple(rec["heading_path"]))] += 1
        if rec["heading_path"] != rec.pop("_orig_path"):
            rec["id"] = make_record_id(
                rec["source"], rec["canonical_url"], rec["heading_path"],
                counters[(rec.get("source"), rec.get("canonical_url"),
                          tuple(rec["heading_path"]))])
    # Meta-description transfer from dropped chrome records.
    by_canonical = collections.defaultdict(list)
    for rec in redacted:
        by_canonical[rec.get("canonical_url")].append(rec)
    for canonical, snippet in meta_by_canonical.items():
        cands = [r for r in by_canonical.get(canonical, [])
                 if r.get("snippet_strategy") != "meta_description"]
        if not cands:
            continue

        def _score(r):
            s = r.get("snippet") or ""
            n = 0
            for a, b in zip(s, snippet):
                if a != b:
                    break
                n += 1
            top = 1 if len(r.get("heading_path") or []) == 1 else 0
            return (-top, -n, len(r.get("heading_path") or []), r["id"])

        target = min(cands, key=_score)
        if target.get("snippet") != snippet:
            target["snippet"] = _neutralize_tag_snippet(snippet)[:SNIPPET_MAX]
            target["snippet_chars"] = len(target["snippet"])
            target["snippet_strategy"] = "meta_description"
            info["meta_transferred_records"] += 1
    cleaned = [ordered_record(r) for r in redacted]
    cleaned.sort(key=lambda r: r["id"])
    return cleaned, info


def _item_keys(item):
    """Identity keys for a skipped/failed audit item: fetched URL,
    plus final/canonical URLs when the crawler recorded them. Any of
    these matching a prior page's keys identifies that page, which
    covers canonical != fetched pages (e.g. fetched /3/tutorial
    stored under canonical /3/tutorial/index.html)."""
    out = set()
    for field in ("url", "final_url", "canonical_url"):
        v = item.get(field)
        if v:
            out.add(page_key(v))
    return out


def _record_page_keys(recs):
    out = set()
    for r in recs:
        for field in ("canonical_url", "url"):
            v = r.get(field)
            if v:
                out.add(page_key(str(v).split("#", 1)[0]))
    return out


def apply_retention(existing_records, crawl_result, pending_gone=None,
                    now_iso=None):
    """Merge a crawl into the prior snapshot without deleting records
    for pages that were not (successfully) fetched this run.

    - fetched pages: new records replace prior ones (via merge);
    - policy-skipped pages (robots_disallowed/noindex/noarchive/
      nosnippet/removed_by_removals): prior records dropped
      immediately;
    - http_404/http_410 (two-strike "gone"): on the first encounter
      prior records are retained and a pending strike is recorded
      (retained_pending_gone_*); only a second consecutive encounter
      of the same page deletes them (removed_gone_*). A successful
      fetch or a policy outcome clears the strike; transient or
      unseen runs neither confirm nor reset it. Pending state is
      per-source {pending_key: {count, first_seen, last_seen,
      status, keys}} and is persisted by the caller in
      _state/pending-gone.json;
    - transient failures and not-attempted pages (timeout/5xx/429/
      403/host stopped|paused|cooldown/robots_unavailable/
      max_pages_exceeded/extract_error/... and pages merely unseen in
      a partial crawl): prior records retained verbatim.

    Matching uses every identity key of a page (canonical_url and
    record url on the prior side; fetched/final/canonical urls on
    the outcome side), so canonical != fetched pages still delete
    correctly. Returns (combined_records, retention_info,
    new_pending_gone)."""
    new_records = list(crawl_result.get("records") or [])
    new_canonicals = {r.get("canonical_url") for r in new_records}
    fetched_keys = set()
    for r in new_records:
        fetched_keys |= _record_page_keys([r])
    # Conditional-GET 304s confirm the stored page unchanged: they
    # retain prior records (counted separately, below) and clear any
    # pending-gone strike like a successful fetch.
    notmod_items = list(crawl_result.get("not_modified_items") or [])
    notmod_keys = set()
    for it in notmod_items:
        notmod_keys |= _item_keys(it)
    fetched_keys |= notmod_keys

    def _keyset(items, reasons):
        out = set()
        for it in items or []:
            if it.get("reason") in reasons:
                out |= _item_keys(it)
        return out

    policy_keys = _keyset(crawl_result.get("skipped_items"),
                          POLICY_SKIP_REASONS)
    gone_items = [it for it in (crawl_result.get("failed_items") or [])
                  if it.get("reason") in GONE_FAIL_REASONS]
    gone_keysets = [(_item_keys(it), it) for it in gone_items]
    transient_keys = (_keyset(crawl_result.get("skipped_items"),
                              TRANSIENT_SKIP_REASONS)
                      | _keyset(crawl_result.get("failed_items"),
                                TRANSIENT_FAIL_REASONS))
    by_canonical = collections.defaultdict(list)
    for r in existing_records:
        by_canonical[r.get("canonical_url")].append(r)
    pending = pending_gone or {}
    # Index prior strikes by every alias key they recorded.
    def _find_pending(page_keys):
        hits = [k for k in sorted(pending)
                if k in page_keys
                or set(pending[k].get("keys") or []) & page_keys]
        return (hits[0], pending[hits[0]]) if hits else (None, None)

    new_pending = {}
    retained = []
    info = dict(DEFAULT_RETENTION)
    info["partial"] = bool(crawl_result.get("partial"))
    seen_at = now_iso or iso_z(now_utc())
    for canonical, recs in sorted(by_canonical.items(),
                                  key=lambda kv: str(kv[0])):
        page_keys = _record_page_keys(recs)
        if canonical in new_canonicals:
            continue  # replaced by freshly fetched records
        pkey, prior = _find_pending(page_keys)
        if page_keys & policy_keys:
            info["removed_policy_pages"] += 1
            info["removed_policy_sections"] += len(recs)
            continue
        matched_gone = [it for ks, it in gone_keysets if ks & page_keys]
        if matched_gone:
            it = matched_gone[0]
            count = int((prior or {}).get("count") or 0) + 1
            status = it.get("status")
            if status is None:
                status = 410 if it.get("reason") == "http_410" else 404
            if count >= 2:
                info["removed_gone_pages"] += 1
                info["removed_gone_sections"] += len(recs)
                continue
            retained.extend(recs)
            info["retained_pending_gone_pages"] += 1
            info["retained_pending_gone_sections"] += len(recs)
            keys = sorted(page_keys | _item_keys(it)
                          | set((prior or {}).get("keys") or []))
            new_pending[pkey or page_key(canonical)] = {
                "count": count,
                "first_seen": (prior or {}).get("first_seen") or seen_at,
                "last_seen": seen_at,
                "status": int(status),
                "keys": keys,
            }
            continue
        retained.extend(recs)
        if page_keys & transient_keys:
            info["retained_transient_pages"] += 1
            info["retained_transient_sections"] += len(recs)
        elif page_keys & notmod_keys:
            info["retained_not_modified_pages"] += 1
            info["retained_not_modified_sections"] += len(recs)
            # 304 confirmation clears any strike (like a fetch):
            # the pending entry is not carried forward.
            continue
        else:
            info["retained_not_attempted_pages"] += 1
            info["retained_not_attempted_sections"] += len(recs)
        if prior is not None:
            # Unseen/transient this run: strike neither confirms nor
            # resets; carry it forward unchanged.
            new_pending[pkey] = dict(prior)
    # Pages fetched successfully clear any strike; strikes for pages
    # no longer in the prior snapshot are pruned.
    existing_key_union = set()
    for recs in by_canonical.values():
        existing_key_union |= _record_page_keys(recs)
    pruned = {}
    for k, entry in new_pending.items():
        if k in fetched_keys or set(entry.get("keys") or []) & fetched_keys:
            continue
        if k in existing_key_union or set(entry.get("keys") or []) & existing_key_union:
            pruned[k] = entry
    info["pending_gone_pages"] = len(pruned)
    return new_records + retained, info, pruned


def evaluate_shrink_gate(existing_records, merged_records, crawl_result,
                         retention_info=None, allow_shrink=False):
    """Anomaly gate: returns a list of errors (empty = pass). Any
    error fails the run for that source before shards/manifests are
    written, so a bad crawl cannot shrink the published index."""
    if allow_shrink:
        return []
    errors = []
    counts = crawl_result.get("counts") or {}
    fetched = int(counts.get("fetched", 0))
    # Conditional-GET 304s confirm pages unchanged without an
    # extraction; they count toward the gate's fetched minimum.
    fetched = fetched + int(counts.get("not_modified", 0))
    failed = int(counts.get("failed", 0))
    partial = bool((retention_info or {}).get("partial")
                   or crawl_result.get("partial"))
    prior_docs = len({r.get("canonical_url") for r in existing_records})
    prior_secs = len(existing_records)
    new_docs = len({r.get("canonical_url") for r in merged_records})
    new_secs = len(merged_records)
    if fetched == 0:
        errors.append("shrink gate: fetched=0 for source (anomaly; "
                      "prior snapshot retained)")
    if prior_secs and new_secs < 0.7 * prior_secs:
        errors.append("shrink gate: record drop >30%% vs prior snapshot "
                      "(%d -> %d)" % (prior_secs, new_secs))
    if prior_docs and new_docs < 0.7 * prior_docs:
        errors.append("shrink gate: page drop >30%% vs prior snapshot "
                      "(%d -> %d)" % (prior_docs, new_docs))
    if prior_docs >= 10 and not partial:
        min_fetched = max(1, int(0.2 * prior_docs))
        if fetched < min_fetched:
            errors.append("shrink gate: fetched=%d below per-source min "
                          "threshold %d (20%% of prior docs=%d)"
                          % (fetched, min_fetched, prior_docs))
    attempts = fetched + failed
    if attempts >= 5 and failed / float(attempts) > 0.5:
        errors.append("shrink gate: failure-rate spike %.2f "
                      "(%d failed / %d attempted)"
                      % (failed / float(attempts), failed, attempts))
    if retention_info and prior_secs:
        removed_secs = (int(retention_info.get("removed_policy_sections", 0))
                        + int(retention_info.get("removed_gone_sections", 0)))
        if removed_secs > 0.3 * prior_secs:
            errors.append("shrink gate: large suspicious removal "
                          "(%d sections removed vs prior %d)"
                          % (removed_secs, prior_secs))
    return errors


# --------------------------------------------------------------------------
# crawl one source
# --------------------------------------------------------------------------
def crawl_source(cfg, fetcher, removals=(), now_fn=now_utc, limit_pages=None,
                 hosts_state=None, force_unpause=False, conditional_state=None,
                 allowlist=None, allowlist_defaults=None):
    source_id = cfg["id"]
    # Effective P1 profile (defaults + legacy + profile overrides).
    _defaults_eff = _defaults_for(allowlist, allowlist_defaults)
    eff = _effective_with_defaults(cfg, _defaults_eff)
    profile_id = compute_profile_id(eff)
    _budget = eff["budget"]
    _discovery_cfg = eff["discovery"]
    _extraction_cfg = eff["extraction"]
    hosts_set = {normalize_host(h, True) for h in cfg.get("hosts", [])}
    prefixes = eff["scope"].get("include_path_prefixes") or \
        (cfg.get("path_prefixes") or ["/"])
    allow_prefixes = cfg.get("path_prefixes") or ["/"]
    strip_www = cfg.get("strip_www", True)
    max_bytes = int(_budget.get("max_response_bytes", 2000000))
    max_pages = int(limit_pages if limit_pages is not None
                    else _budget.get("max_pages", 300))
    attempts_cap = int(_budget.get("max_attempts", 4 * max_pages))
    if limit_pages is not None:
        attempts_cap = min(attempts_cap, 4 * int(limit_pages))
    cfg_delay = float(_budget.get("delay_seconds", 1.0))
    max_redirects_eff = int(_budget.get("max_redirects", MAX_REDIRECTS))
    max_depth = int(_discovery_cfg.get("max_depth", 4))
    follow_links = bool(_discovery_cfg.get("follow_links", True))
    exclude_patterns = list(eff["scope"].get("exclude_path_patterns") or [])
    conditional_state = conditional_state or {}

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

    def profile_excluded(disp):
        if not exclude_patterns:
            return False
        parts = urlsplit(disp)
        path = parts.path or "/"
        pathq = path + (("?" + parts.query) if parts.query else "")
        return any(fnmatch.fnmatchcase(path, p) or fnmatch.fnmatchcase(pathq, p)
                   for p in exclude_patterns)

    def classify(disp):
        """None = in-scope candidate; else the skip reason to count."""
        if host_of(disp, True) not in hosts_set:
            return "allowlist_out"
        if not url_matches_prefix(disp, prefixes):
            return "disallowed_path"
        if profile_excluded(disp):
            return "profile_excluded"
        return None

    seen = {}
    counted = set()
    skipped_counter = collections.Counter()
    failed_counter = collections.Counter()
    notmod_counter = collections.Counter()
    skipped_items, failed_items, not_modified_items = [], [], []
    conditional_updates = {}
    stop_reasons = set()
    # S1 prospecting evidence: external (allowlist-out) outlinks of
    # fetched pages as (origin_url, target_url) observations, URLs
    # only -- never bodies. Aggregated into _state/candidates.json
    # by scripts/prospect.py; never followed by this crawl.
    external_outlinks = []
    _external_seen = set()

    def record_skip(key, reason, url, final_url=None, canonical_url=None):
        if key in counted:
            return
        counted.add(key)
        seen[key] = reason
        skipped_counter[reason] += 1
        item = {"url": url, "reason": reason}
        if final_url:
            item["final_url"] = final_url
        if canonical_url:
            item["canonical_url"] = canonical_url
        skipped_items.append(item)

    def record_fail(key, reason, url, status=None, final_url=None,
                    canonical_url=None):
        if key in counted:
            return
        counted.add(key)
        seen[key] = reason
        failed_counter[reason] += 1
        item = {"url": url, "reason": reason}
        if status is not None:
            item["status"] = int(status)
        if final_url:
            item["final_url"] = final_url
        if canonical_url:
            item["canonical_url"] = canonical_url
        failed_items.append(item)

    def record_not_modified(key, url, final_url=None, canonical_url=None):
        if key in counted:
            return
        counted.add(key)
        seen[key] = "not_modified"
        notmod_counter["not_modified"] += 1
        item = {"url": url, "reason": "not_modified"}
        if final_url:
            item["final_url"] = final_url
        if canonical_url:
            item["canonical_url"] = canonical_url
        not_modified_items.append(item)

    queue = collections.deque()
    queued = set()

    def enqueue_candidate(raw_url, depth):
        """Classify + queue one candidate. Returns "queued",
        "duplicate", or the skip reason that was counted."""
        if not raw_url:
            return "duplicate"
        k = key_of(raw_url)
        if not k or k in seen or k in queued or k in counted:
            return "duplicate"
        disp = disp_of(raw_url)
        reason = classify(disp)
        if reason is not None:
            record_skip(k, reason, disp)
            return reason
        queue.append((k, disp, depth))
        queued.add(k)
        return "queued"

    robots_cache = {}
    robots_requests = 0
    retry_after_hosts = {}   # hk -> aware datetime (Retry-After)

    def _note_retry_after(hk, dt):
        if dt is not None and hk:
            if hk not in retry_after_hosts or dt > retry_after_hosts[hk]:
                retry_after_hosts[hk] = dt

    def robots_for(disp_url):
        nonlocal robots_requests
        hk = host_of(disp_url, True)
        if hk not in robots_cache:
            cached = None
            if hosts_state:
                entry = (hosts_state.get("hosts") or {}).get(hk) or {}
                # hosts_state keys are normalized hosts, but be lenient
                # about a www-prefixed key for the same host.
                if not entry:
                    for k2, v2 in (hosts_state.get("hosts") or {}).items():
                        if normalize_host(k2, True) == hk:
                            entry = v2
                            break
                cached = entry.get("robots")
            info = fetch_robots(disp_url, fetcher, now_dt=now_fn(),
                                cached=cached)
            robots_requests += info.get("requests_made", 1)
            robots_cache[hk] = info
            _note_retry_after(hk, info.get("retry_after_dt"))
            disp_host = urlsplit(disp_url).hostname or ""
            if hasattr(fetcher, "set_delay"):
                fetcher.set_delay(disp_host, max(cfg_delay, info.get("crawl_delay") or 0))
                fetcher.set_delay(hk, max(cfg_delay, info.get("crawl_delay") or 0))
        return robots_cache[hk]

    start_dt = now_fn()
    paused_hosts = set()
    cooldown_hosts = set()
    if hosts_state and not force_unpause:
        for hk, entry in (hosts_state.get("hosts") or {}).items():
            health = entry.get("health") or {}
            nhk = normalize_host(hk, True)
            if health.get("paused"):
                paused_hosts.add(nhk)
            cd_until = _parse_iso_z(health.get("cooldown_until"))
            if cd_until is not None and start_dt < cd_until:
                cooldown_hosts.add(nhk)

    # -- P1 discovery pre-pass: seeds, then sitemap candidates
    # (lastmod-descending), then llms.txt links; BFS links follow
    # during the main loop (depth-guarded). Every discovered
    # candidate is classified/counted through enqueue_candidate;
    # discovery-document failures are tallied in discovery_info
    # (never silent). Paused/cooldown hosts are skipped entirely.
    discovery_info = {
        "profile_id": profile_id,
        "seeds": 0,
        "sitemap_mode": _discovery_cfg.get("sitemap", "auto"),
        "sitemap_urls_considered": 0, "sitemap_fetches": 0,
        "sitemap_entries": 0, "sitemap_in_scope": 0,
        "sitemap_out_of_scope": 0, "sitemap_duplicates": 0,
        "sitemap_truncated": False, "sitemap_errors": {},
        "sitemap_hosts_skipped": 0,
        "llms_txt_mode": _discovery_cfg.get("llms_txt", "off"),
        "llms_fetches": 0, "llms_links": 0, "llms_full_skipped": 0,
        "llms_in_scope": 0, "llms_out_of_scope": 0, "llms_duplicates": 0,
        "llms_truncated": False, "llms_errors": {},
        "llms_hosts_skipped": 0,
        "discovered_in_scope": 0, "discovered_out_of_scope": 0,
        "profile_excluded": 0,
        "links_not_followed": 0, "max_depth": max_depth,
    }
    discovery_requests = 0

    def _tally(errors, reason):
        errors[reason] = errors.get(reason, 0) + 1

    def _tally_enqueue(raw_url, in_key, out_key, dup_key):
        status = enqueue_candidate(raw_url, 0)
        if status == "queued":
            discovery_info[in_key] += 1
            discovery_info["discovered_in_scope"] += 1
        elif status == "duplicate":
            discovery_info[dup_key] += 1
        elif status == "profile_excluded":
            # Counted in the manifest reason tallies; discovery keeps
            # it separate from allowlist-out summarisation.
            discovery_info["profile_excluded"] += 1
        else:
            discovery_info[out_key] += 1
            discovery_info["discovered_out_of_scope"] += 1
        return status

    def _fetch_discovery(url, cap_bytes, counter_key, errors):
        """Fetch one discovery document (sitemap/llms.txt) with
        manual redirects (profile cap), allowlist-host and robots
        checks on every hop, and a transport byte bound. Returns
        (FetchResult|None, error_reason|None)."""
        nonlocal discovery_requests
        if host_of(url, True) not in hosts_set:
            _tally(errors, "allowlist_out")
            return None, "allowlist_out"
        hk0 = host_of(url, True)
        if hk0 in paused_hosts or hk0 in cooldown_hosts:
            return None, "host_skipped"
        current = url
        visited = {url}
        res = None
        for hop in range(max_redirects_eff + 1):
            rinfo = robots_for(current)
            if not rinfo["available"]:
                _note_retry_after(host_of(current, True),
                                  rinfo.get("retry_after_dt"))
                _tally(errors, "robots_unavailable")
                return None, "robots_unavailable"
            if not robots_can_fetch(rinfo["parser"], UA_TOKEN, current):
                _tally(errors, "robots_disallowed")
                return None, "robots_disallowed"
            res = _fetch(fetcher, current, max_bytes=int(cap_bytes))
            discovery_requests += 1
            discovery_info[counter_key] += 1
            if res.error:
                _tally(errors, res.error)
                return None, res.error
            if res.status in REDIRECT_STATUSES and res.headers.get("location"):
                if hop >= max_redirects_eff:
                    _tally(errors, "too_many_redirects")
                    return None, "too_many_redirects"
                nxt = urljoin(res.final_url or current,
                              res.headers["location"])
                if host_of(nxt, True) not in hosts_set:
                    _tally(errors, "allowlist_out")
                    return None, "allowlist_out"
                if nxt in visited:
                    _tally(errors, "too_many_redirects")
                    return None, "too_many_redirects"
                visited.add(nxt)
                current = nxt
                continue
            break
        if res is None:
            _tally(errors, "network_error")
            return None, "network_error"
        if host_of(res.final_url or current, True) not in hosts_set:
            _tally(errors, "allowlist_out")
            return None, "allowlist_out"
        if res.status != 200:
            reason = "http_%d" % (res.status or 0)
            _tally(errors, reason)
            return None, reason
        if len(res.body or b"") > int(cap_bytes):
            _tally(errors, "too_large")
            return None, "too_large"
        return res, None

    for seed in _discovery_cfg.get("seeds") or []:
        discovery_info["seeds"] += 1
        enqueue_candidate(seed, 0)

    _sitemap_mode = _discovery_cfg.get("sitemap", "auto")
    if _sitemap_mode != "off":
        _cfg_hosts = _dedup_preserve([h for h in cfg.get("hosts", []) if h])
        _robots_sitemaps = []
        if _sitemap_mode == "auto":
            for _h in _cfg_hosts:
                if normalize_host(_h, True) in paused_hosts or \
                        normalize_host(_h, True) in cooldown_hosts:
                    discovery_info["sitemap_hosts_skipped"] += 1
                    continue
                _ri = robots_for("https://%s/" % _h)
                if not _ri["available"]:
                    _note_retry_after(normalize_host(_h, True),
                                      _ri.get("retry_after_dt"))
                    _tally(discovery_info["sitemap_errors"],
                           "robots_unavailable")
                else:
                    _robots_sitemaps.extend(
                        getattr(_ri["parser"], "sitemaps", []) or [])
        _sm_candidates = []
        if _sitemap_mode == "auto":
            _sm_candidates.extend(_robots_sitemaps)
        _sm_candidates.extend(_discovery_cfg.get("sitemap_urls") or [])
        _sm_candidates = _dedup_preserve(
            [u.strip() for u in _sm_candidates if u and u.strip()])
        if _sitemap_mode == "auto" and not _sm_candidates:
            for _h in _cfg_hosts:
                if normalize_host(_h, True) in paused_hosts or \
                        normalize_host(_h, True) in cooldown_hosts:
                    discovery_info["sitemap_hosts_skipped"] += 1
                    continue
                _sm_candidates.append("https://%s/sitemap.xml" % _h)
            _sm_candidates = _dedup_preserve(_sm_candidates)
        discovery_info["sitemap_urls_considered"] = len(_sm_candidates)
        _sm_entries = []
        _sm_cap = int(_discovery_cfg.get("sitemap_max_bytes", 5000000))
        _sm_max_urls = int(_discovery_cfg.get("sitemap_max_urls", 2000))
        _sm_max_children = int(_discovery_cfg.get("sitemap_max_children", 10))

        def _handle_sitemap_body(body, depth):
            remaining = max(0, _sm_max_urls - len(_sm_entries))
            parsed = parse_sitemap(
                body, max_bytes=_sm_cap,
                max_urls=max(remaining, _sm_max_children, 1))
            if parsed["error"]:
                _tally(discovery_info["sitemap_errors"], parsed["error"])
                return
            if parsed["kind"] != "index":
                # sitemap_entries counts page candidates; child
                # sitemap locs of an index are not page entries.
                discovery_info["sitemap_entries"] += int(parsed["total"])
            if parsed["truncated"]:
                discovery_info["sitemap_truncated"] = True
            if parsed["kind"] == "index":
                if depth > 0:
                    _tally(discovery_info["sitemap_errors"], "nested_index")
                    discovery_info["sitemap_truncated"] = True
                    return
                children = parsed["entries"][:_sm_max_children]
                if int(parsed["total"]) > len(children):
                    discovery_info["sitemap_truncated"] = True
                for child in children:
                    _cres, _cerr = _fetch_discovery(
                        child["loc"], _sm_cap, "sitemap_fetches",
                        discovery_info["sitemap_errors"])
                    if _cerr is None and _cres is not None:
                        _handle_sitemap_body(_cres.body, depth + 1)
            else:
                _sm_entries.extend(parsed["entries"][:remaining])
                if discovery_info["sitemap_entries"] > len(_sm_entries):
                    discovery_info["sitemap_truncated"] = True

        for _sm_url in _sm_candidates:
            _hk = host_of(_sm_url, True)
            if _hk in paused_hosts or _hk in cooldown_hosts:
                discovery_info["sitemap_hosts_skipped"] += 1
                continue
            _res, _err = _fetch_discovery(
                _sm_url, _sm_cap, "sitemap_fetches",
                discovery_info["sitemap_errors"])
            if _err is None and _res is not None:
                _handle_sitemap_body(_res.body, 0)
        # Prefer freshest candidates: lastmod descending (unknown
        # lastmod last), then URL ascending for determinism.
        _sm_entries.sort(key=lambda e: (
            -(e.get("lastmod_ts") or 0) if e.get("lastmod_ts") is not None
            else float("inf"), e.get("loc") or ""))
        for _entry in _sm_entries:
            _tally_enqueue(_entry.get("loc"), "sitemap_in_scope",
                           "sitemap_out_of_scope", "sitemap_duplicates")

    if _discovery_cfg.get("llms_txt") == "links":
        _llms_cap = int(_discovery_cfg.get("llms_max_bytes", 500000))
        _llms_urls = list(_discovery_cfg.get("llms_txt_urls") or [])
        if not _llms_urls:
            _llms_urls = ["https://%s/llms.txt" % h
                          for h in _dedup_preserve(
                              [h for h in cfg.get("hosts", []) if h])]
        for _lu in _dedup_preserve(_llms_urls):
            _hk = host_of(_lu, True)
            if _hk in paused_hosts or _hk in cooldown_hosts:
                discovery_info["llms_hosts_skipped"] += 1
                continue
            _res, _err = _fetch_discovery(
                _lu, _llms_cap, "llms_fetches", discovery_info["llms_errors"])
            if _err is not None or _res is None:
                continue
            _text = (_res.body or b"").decode("utf-8", "replace")
            _links, _full_skipped, _ltrunc = parse_llms_links(
                _text, _res.final_url or _lu,
                max_links=int(_discovery_cfg.get("llms_max_links", 500)))
            discovery_info["llms_links"] += len(_links)
            discovery_info["llms_full_skipped"] += int(_full_skipped)
            if _ltrunc:
                discovery_info["llms_truncated"] = True
            for _link in _links:
                _tally_enqueue(_link, "llms_in_scope",
                               "llms_out_of_scope", "llms_duplicates")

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
        key, disp, depth = queue.popleft()
        queued.discard(key)
        if key in counted or seen.get(key) in ("fetched", "not_modified"):
            continue
        # Budget semantics: max_pages caps *fetched* (record-contributing)
        # pages; conditional-GET 304s and non-contributing attempts
        # (redirect-out, too_large, not_html, errors) do not consume
        # it, but the profile max_attempts cap (<= 4x max_pages)
        # bounds total fetches. Remaining queued URLs are all
        # accounted as max_pages_exceeded.
        if fetched_pages >= max_pages or fetch_attempts >= attempts_cap:
            record_skip(key, "max_pages_exceeded", disp)
            continue
        hk = host_of(disp, True)
        if hk in stopped:
            record_skip(key, "host_stopped", disp)
            continue
        if hk in paused_hosts:
            record_skip(key, "host_paused", disp)
            continue
        if hk in cooldown_hosts:
            record_skip(key, "host_cooldown", disp)
            continue
        rinfo = robots_for(disp)
        if not rinfo["available"]:
            _note_retry_after(hk, rinfo.get("retry_after_dt"))
            record_skip(key, "robots_unavailable", disp)
            continue
        if not robots_can_fetch(rinfo["parser"], UA_TOKEN, disp):
            record_skip(key, "robots_disallowed", disp)
            continue
        if matches_removals(key, list(removals)):
            record_skip(key, "removed_by_removals", disp)
            continue
        if profile_excluded(disp):
            record_skip(key, "profile_excluded", disp)
            continue
        # Conditional GET: validators stored per page in
        # _state/conditional.json (never any body/html). A 304 is
        # handled below as not_modified without extraction.
        _cond_entry = None
        for _ck in (key, page_key(disp)):
            _cand = conditional_state.get(_ck)
            if isinstance(_cand, dict) and (_cand.get("etag") or _cand.get("last_modified")):
                _cond_entry = _cand
                break
        _cond_headers = {}
        if _cond_entry:
            if _cond_entry.get("etag"):
                _cond_headers["If-None-Match"] = _cond_entry["etag"]
            if _cond_entry.get("last_modified"):
                _cond_headers["If-Modified-Since"] = _cond_entry["last_modified"]
        res = _fetch(fetcher, disp, headers=_cond_headers or None)
        fetch_attempts += 1
        now_dt = now_fn()
        fetched_at = iso_z(now_dt)
        if fetched_from is None:
            fetched_from = fetched_at
        fetched_to = fetched_at
        # Manual redirect following: every hop (and the final URL
        # below) is scope/robots/removals checked *before* fetching
        # or storing anything at that URL. A same-host redirect into
        # a Disallow prefix therefore blocks.
        aborted = False
        _redirects = 0
        _visited = {disp}
        while not res.error and res.status in REDIRECT_STATUSES \
                and res.headers.get("location"):
            if _redirects >= max_redirects_eff:
                record_fail(key, "too_many_redirects", disp, res.status)
                aborted = True
                break
            _next_raw = urljoin(res.final_url or disp,
                                res.headers["location"])
            _next_disp = disp_of(_next_raw)
            _next_key = key_of(_next_disp)
            # Loop detection on the *raw* URL: the normalized display
            # form strips trailing slashes, so "/3" -> "/3/" would
            # otherwise look like a self-loop (and fetching the
            # normalized form would bounce forever).
            if _next_raw in _visited:
                record_fail(key, "too_many_redirects", disp, res.status)
                aborted = True
                break
            _visited.add(_next_raw)
            if not in_scope(_next_disp):
                record_skip(key, out_reason(_next_disp), disp)
                aborted = True
                break
            if profile_excluded(_next_disp):
                record_skip(key, "profile_excluded", disp,
                            final_url=_next_disp, canonical_url=_next_key)
                aborted = True
                break
            _nhk = host_of(_next_disp, True)
            if _nhk in stopped:
                record_skip(key, "host_stopped", disp)
                aborted = True
                break
            if _nhk in paused_hosts:
                record_skip(key, "host_paused", disp)
                aborted = True
                break
            if _nhk in cooldown_hosts:
                record_skip(key, "host_cooldown", disp)
                aborted = True
                break
            _nrinfo = robots_for(_next_disp)
            if not _nrinfo["available"]:
                _note_retry_after(_nhk, _nrinfo.get("retry_after_dt"))
                record_skip(key, "robots_unavailable", disp,
                            final_url=_next_disp, canonical_url=_next_key)
                aborted = True
                break
            if not robots_can_fetch(_nrinfo["parser"], UA_TOKEN,
                                    _next_disp, _next_raw):
                record_skip(key, "robots_disallowed", disp,
                            final_url=_next_disp, canonical_url=_next_key)
                aborted = True
                break
            if matches_removals(_next_key, list(removals)):
                record_skip(key, "removed_by_removals", disp,
                            final_url=_next_disp, canonical_url=_next_key)
                aborted = True
                break
            _redirects += 1
            res = _fetch(fetcher, _next_raw)
            fetch_attempts += 1
            now_dt = now_fn()
            fetched_at = iso_z(now_dt)
            fetched_to = fetched_at
        if aborted:
            continue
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
        _final_reason = classify(final_disp)
        if _final_reason is not None:
            record_skip(key, _final_reason, disp,
                        final_url=final_disp, canonical_url=final_key)
            seen.setdefault(final_key, "fetched")
            continue
        # Redirect-final URL robots check (covers fetchers/transports
        # that resolve redirects internally and only report final_url,
        # as well as manual hops above): never store a page whose
        # final URL is disallowed or whose robots are unavailable.
        _frinfo = robots_for(final_disp)
        if not _frinfo["available"]:
            _note_retry_after(host_of(final_disp, True),
                              _frinfo.get("retry_after_dt"))
            record_skip(key, "robots_unavailable", disp,
                        final_url=final_disp, canonical_url=final_key)
            continue
        if not robots_can_fetch(_frinfo["parser"], UA_TOKEN, final_disp,
                                resolution_base):
            record_skip(key, "robots_disallowed", disp,
                        final_url=final_disp, canonical_url=final_key)
            continue
        if status == 304:
            # Unchanged per the stored validators: skip extraction,
            # keep prior records (retention counts them via
            # not_modified_items), refresh the validator aliases.
            _canon304 = final_key
            if _cond_entry and _cond_entry.get("canonical_url"):
                _canon304 = key_of(_cond_entry["canonical_url"])
            record_not_modified(key, disp, final_url=final_disp,
                                canonical_url=_canon304)
            seen[key] = "not_modified"
            seen.setdefault(final_key, "not_modified")
            processed_canonical.setdefault(_canon304, key)
            if _cond_entry:
                _upd = {"etag": _cond_entry.get("etag"),
                        "last_modified": _cond_entry.get("last_modified"),
                        "final_url": final_disp,
                        "canonical_url": _canon304,
                        "links": list(_cond_entry.get("links") or [])}
                for _alias in {key, final_key, _canon304}:
                    conditional_updates[_alias] = dict(_upd)
            consec_5xx[hk] = 0
            # A 304 carries no links; re-seed the BFS frontier from
            # the outlinks stored with the validators (URLs only).
            if follow_links and _cond_entry:
                for _slink in _cond_entry.get("links") or []:
                    _sk = key_of(_slink)
                    if not _sk or _sk in seen or _sk in queued or _sk in counted:
                        continue
                    if depth + 1 > max_depth:
                        record_skip(_sk, "max_depth_exceeded",
                                    disp_of(_slink))
                        continue
                    enqueue_candidate(_slink, depth + 1)
            continue
        if status in (401, 403, 429):
            _note_retry_after(hk, parse_retry_after(
                res.headers.get("retry-after"), now_dt))
            record_fail(key, "http_%d" % status, disp, status,
                        final_url=final_disp, canonical_url=final_key)
            stopped[hk] = "http_%d" % status
            stop_reasons.add("http_%d" % status)
            continue
        if status is not None and 500 <= status <= 599:
            _note_retry_after(hk, parse_retry_after(
                res.headers.get("retry-after"), now_dt))
            record_fail(key, "http_5xx", disp, status,
                        final_url=final_disp, canonical_url=final_key)
            consec_5xx[hk] += 1
            if consec_5xx[hk] >= 5:
                stopped[hk] = "http_5xx"
                stop_reasons.add("http_5xx")
            continue
        if status in (404, 410):
            record_fail(key, "http_%d" % status, disp, status,
                        final_url=final_disp, canonical_url=final_key)
            continue
        if status != 200:
            reason = "too_many_redirects" if status and 300 <= status < 400 else "http_%s" % status
            if reason.startswith("http_") and reason not in ALLOWED_FAILED:
                reason = "network_error"
            record_fail(key, reason, disp, status,
                        final_url=final_disp, canonical_url=final_key)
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
            record_skip(key, "too_large", disp,
                        final_url=final_disp, canonical_url=final_key)
            continue
        sample = body[:120000].decode("utf-8", errors="ignore").lower()
        if res.headers.get("cf-mitigated", "").lower() == "challenge" or \
                any(m in sample for m in CAPTCHA_MARKERS):
            record_fail(key, "captcha_challenge", disp, status,
                        final_url=final_disp, canonical_url=final_key)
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
            record_skip(key, "not_html", disp,
                        final_url=final_disp, canonical_url=final_key)
            continue
        try:
            extraction = extract(text, final_disp, _extraction_cfg)
            directives = expand_robots_directives(
                parse_robots_directives(extraction["meta_robots"])
                | parse_robots_directives([res.headers.get("x-robots-tag", "")]))
            # Canonical first: policy skips must carry the canonical
            # identity so retention can match prior records whose
            # canonical_url differs from the fetched URL.
            canonical_key, canonical_disp = final_key, final_disp
            chref = extraction.get("canonical_href")
            if chref:
                abs_can = urljoin(resolution_base, chref)
                if host_of(abs_can, True) in hosts_set and url_matches_prefix(abs_can, prefixes):
                    canonical_key = key_of(abs_can)
                    canonical_disp = disp_of(abs_can)
            if "noindex" in directives:
                record_skip(key, "noindex", disp,
                            final_url=final_disp, canonical_url=canonical_key)
                continue
            if "noarchive" in directives:
                record_skip(key, "noarchive", disp,
                            final_url=final_disp, canonical_url=canonical_key)
                continue
            if "nosnippet" in directives:
                record_skip(key, "nosnippet", disp,
                            final_url=final_disp, canonical_url=canonical_key)
                continue
            # S1 max-snippet (DESIGN §11.1.2): 0 behaves like
            # nosnippet; a positive cap tightens this page's
            # snippets via build_records below (never loosens).
            _max_snippet = parse_max_snippet(
                list(extraction.get("meta_robots") or [])
                + [res.headers.get("x-robots-tag", "")])
            if _max_snippet == 0:
                record_skip(key, "nosnippet", disp,
                            final_url=final_disp, canonical_url=canonical_key)
                continue
            if canonical_key in processed_canonical and \
                    processed_canonical[canonical_key] != key:
                record_skip(key, "duplicate", disp,
                            final_url=final_disp, canonical_url=canonical_key)
                continue
            processed_canonical[canonical_key] = key
            lastmod = http_date_to_iso(res.headers.get("last-modified"))
            page_records = build_records(cfg, extraction, final_disp,
                                         canonical_key, fetched_at, status,
                                         ctype or "text/html", lastmod,
                                         effective=eff, profile_id=profile_id,
                                         snippet_max_override=_max_snippet)
        except Exception:
            record_fail(key, "extract_error", disp, status,
                        final_url=final_disp, canonical_url=final_key)
            continue
        records.extend(page_records)
        fetched_pages += 1
        if extraction.get("noheadings_fallback"):
            noheadings += 1
        seen[key] = "fetched"
        seen.setdefault(final_key, "fetched")
        # Persist per-page validators for the next conditional GET
        # (state only; aliases cover fetched/final/canonical keys),
        # plus the page's resolved outlinks (URLs only, capped) so
        # a later 304 can re-seed the BFS frontier.
        _stored_links = []
        if follow_links and "nofollow" not in directives:
            _seen_link_keys = set()
            for _href in extraction["links"]:
                _h = (_href or "").strip()
                if not _h or _h.startswith(("#", "mailto:", "tel:",
                                            "javascript:", "data:")):
                    continue
                _abs = urljoin(resolution_base, _h)
                if urlsplit(_abs).scheme.lower() not in ("http", "https"):
                    continue
                _lk = key_of(_abs)
                if _lk in _seen_link_keys:
                    continue
                _seen_link_keys.add(_lk)
                _ldisp = disp_of(_abs)
                # Only in-scope outlinks are worth persisting for
                # frontier re-seeding (bounded state size); other
                # links are re-counted whenever the page is fetched.
                if classify(_ldisp) is not None:
                    continue
                _stored_links.append(_ldisp)
                if len(_stored_links) >= 50:
                    break
        _upd = {"etag": res.headers.get("etag"),
                "last_modified": res.headers.get("last-modified"),
                "final_url": final_disp,
                "canonical_url": canonical_key,
                "links": _stored_links}
        for _alias in {key, final_key, canonical_key}:
            conditional_updates[_alias] = dict(_upd)
        if "nofollow" in directives:
            pass
        elif not follow_links:
            discovery_info["links_not_followed"] += len(
                [h for h in extraction["links"] if h])
        else:
            for href in extraction["links"]:
                h = (href or "").strip()
                if not h or h.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                    continue
                abs_url = urljoin(resolution_base, h)
                if urlsplit(abs_url).scheme.lower() not in ("http", "https"):
                    continue
                lk = key_of(abs_url)
                if not lk:
                    continue
                ldisp = disp_of(abs_url)
                _lreason = classify(ldisp)
                if _lreason == "allowlist_out":
                    # S1 prospecting observation (not followed):
                    # record every distinct (origin, target) pair
                    # even when the target was already counted from
                    # another origin this run.
                    _obs = (final_disp, ldisp)
                    if _obs not in _external_seen:
                        _external_seen.add(_obs)
                        external_outlinks.append(
                            {"origin_url": final_disp, "target_url": ldisp})
                if lk in seen or lk in queued or lk in counted:
                    continue
                if _lreason is not None:
                    record_skip(lk, _lreason, ldisp)
                    continue
                if depth + 1 > max_depth:
                    record_skip(lk, "max_depth_exceeded", ldisp)
                    continue
                queue.append((lk, ldisp, depth + 1))
                queued.add(lk)

    accounted = (fetched_pages + sum(skipped_counter.values())
                 + sum(failed_counter.values())
                 + sum(notmod_counter.values()))
    return {
        "records": records,
        "counts": {"fetched": fetched_pages,
                   "skipped": sum(skipped_counter.values()),
                   "failed": sum(failed_counter.values()),
                   "not_modified": sum(notmod_counter.values())},
        "accounted": accounted,
        "skipped_counter": dict(skipped_counter),
        "failed_counter": dict(failed_counter),
        "not_modified_counter": dict(notmod_counter),
        "skipped_items": skipped_items,
        "failed_items": failed_items,
        "not_modified_items": not_modified_items,
        "conditional": conditional_updates,
        "external_outlinks": sorted(external_outlinks,
                                     key=lambda o: (o["origin_url"],
                                                    o["target_url"])),
        "discovery": discovery_info,
        "profile": eff,
        "profile_id": profile_id,
        "requests": robots_requests + fetch_attempts + discovery_requests,
        "fetch_attempts": fetch_attempts,
        "fetched_from": fetched_from,
        "fetched_to": fetched_to,
        "noheadings_fallback": noheadings,
        "stopped": stopped,
        "stop_reasons": sorted(stop_reasons),
        "robots": robots_cache,
        "fingerprints": fingerprints,
        "retry_after": {k: iso_z(v) for k, v in retry_after_hosts.items()},
        "cooldown_hosts": sorted(cooldown_hosts),
        "paused_hosts": sorted(paused_hosts),
        "partial": limit_pages is not None,
        "limit_pages": limit_pages,
    }


def _source_run_clock(run_dt):
    """Deterministic per-source clock for one crawl run: the k-th
    now_fn() call of a source returns run_dt + (k-1) seconds. Within
    a source the call sequence is fixed given the same fetched data
    (the crawl loop itself is serial), so records' fetched_at and
    Retry-After/cooldown bases are identical for --workers 1 and
    --workers N; only one source's worker thread ever calls its own
    clock, so no locking is needed."""
    state = {"n": 0}

    def _now():
        dt = run_dt + timedelta(seconds=state["n"])
        state["n"] += 1
        return dt

    return _now


def crawl_selected_sources(cfgs, *, fetcher_factory, workers=1,
                           removals=(), hosts_state=None,
                           conditional_by_source=None, allowlist=None,
                           limit_pages=None, force_unpause=False,
                           root=None, clock_factory=None):
    """Phase 1 of a parallel crawl: run crawl_source() per source,
    optionally concurrently, and return per-source outcomes sorted
    by source id -- completion order never leaks into the result.

    Each worker is fully independent: its own fetcher (built by
    `fetcher_factory(cfg)` *in the worker thread*, so per-source
    transports are never shared), its own clock (from
    `clock_factory(cfg)`, default wall clock), a deep copy of the
    read-only hosts-state snapshot and of its own conditional-GET
    slice. A source raising, stopping its host (401/403/429/
    CAPTCHA/...), or failing robots is captured in that source's
    outcome only; other sources proceed unaffected. Nothing is
    written to disk here (existing shards are only read, when
    `root` is given): retention/shrink-gate/audit, shard and
    manifest writes, and every shared-state update happen later,
    single-threaded, in source-id order (see cmd_crawl), which is
    what makes the outputs byte-identical between workers=1 and
    workers=N given the same fetched data and run timestamp.

    Outcome: {"cfg", "source_id", "existing", "result", "error",
    "traceback"} with exactly one of result/error set. On
    KeyboardInterrupt, pending futures are cancelled, running
    workers are not waited for, nothing has been written, and the
    interrupt propagates."""
    ordered = sorted(cfgs, key=lambda c: c["id"])
    # Callers normally pass an already-resolved count (cmd_crawl
    # resolves CLI > env > default); resolve_crawl_workers keeps an
    # explicit value authoritative and clamps it to the selection.
    effective = resolve_crawl_workers(workers, len(ordered), environ={})
    conditional_by_source = conditional_by_source or {}

    def _one(cfg):
        sid = cfg["id"]
        try:
            existing = load_existing_records(root, sid) if root else []
            fetcher = fetcher_factory(cfg)
            now_fn = clock_factory(cfg) if clock_factory else now_utc
            cond_state = copy.deepcopy(
                conditional_by_source.get(sid) or {})
            if root is not None:
                # Only condition on pages present in the prior
                # snapshot: validators persisted without their
                # snapshot (e.g. conditional state merged from a
                # held-back partial crawl of a first-publish source)
                # would turn pages into record-less 304s that
                # retention cannot restore (live S1 finding:
                # doc-rust-lang-org first published 1 of 4 docs).
                cond_state = _filter_conditional_to_snapshot(
                    cond_state, existing)
            result = crawl_source(
                cfg, fetcher, removals=removals, now_fn=now_fn,
                limit_pages=limit_pages,
                hosts_state=copy.deepcopy(hosts_state) if hosts_state else None,
                force_unpause=force_unpause,
                conditional_state=cond_state,
                allowlist=allowlist)
            return {"cfg": cfg, "source_id": sid, "existing": existing,
                    "result": result, "error": None, "traceback": None}
        except Exception as ex:  # per-source isolation (see docstring)
            return {"cfg": cfg, "source_id": sid, "existing": [],
                    "result": None, "error": str(ex),
                    "traceback": traceback.format_exc()}

    if effective <= 1 or len(ordered) <= 1:
        return [_one(cfg) for cfg in ordered]
    outcomes = {}
    by_id = {c["id"]: c for c in ordered}
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=effective, thread_name_prefix="vi-crawl")
    futures = {}
    try:
        for cfg in ordered:
            futures[executor.submit(_one, cfg)] = cfg["id"]
        for fut in concurrent.futures.as_completed(futures):
            sid = futures[fut]
            try:
                outcomes[sid] = fut.result()
            except Exception as ex:  # belt-and-braces; _one captures
                outcomes[sid] = {"cfg": by_id[sid],
                                 "source_id": sid, "existing": [],
                                 "result": None, "error": str(ex),
                                 "traceback": traceback.format_exc()}
    except KeyboardInterrupt:
        for fut in futures:
            fut.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown(wait=True)
    return [outcomes[c["id"]] for c in ordered]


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
                   built_at, updated_at, snapshot_commit, noheadings=0,
                   retention=None, profile=None, profile_id=None,
                   distribution=None):
    if profile is None or profile_id is None:
        _eff_calc, _pid_calc = profile_and_id(cfg)
        if profile is None:
            profile = _eff_calc
        if profile_id is None:
            profile_id = _pid_calc
    if distribution is None:
        distribution = resolve_distribution({})
    counts = {"fetched": int(counts.get("fetched", 0)),
              "skipped": int(counts.get("skipped", 0)),
              "failed": int(counts.get("failed", 0)),
              "not_modified": int(counts.get("not_modified", 0))}
    crawl_info = dict(crawl_info or {})
    crawl_info.setdefault("discovery", {})
    crawl_info["profile_id"] = profile_id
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
        "profile_id": profile_id,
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
    # Retention accounting is always emitted (zero/default where the
    # caller provides none) so every source manifest has one shape.
    merged_retention = dict(DEFAULT_RETENTION)
    if retention:
        merged_retention.update(retention)
    version_obj["retention"] = merged_retention
    return {
        "schema_version": SCHEMA_VERSION,
        "source_id": cfg["id"],
        "profile_id": profile_id,
        "profile": profile,
        "distribution": distribution,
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
    distribution = resolve_distribution(allowlist)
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
        docs = sections = skipped = failed = not_modified = 0
        versions = []
        for v in man.get("versions", []):
            st = v.get("stats") or {}
            ct = v.get("counts") or {}
            docs += int(st.get("docs", 0))
            sections += int(st.get("sections", 0))
            skipped += int(ct.get("skipped", 0))
            failed += int(ct.get("failed", 0))
            not_modified += int(ct.get("not_modified", 0))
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
            "profile_id": man.get("profile_id"),
            "manifest": "sources/%s/manifest.json" % sid,
            "manifest_sha256": sha256_hex(mpath.read_bytes()),
            "updated_at": man.get("updated_at"),
            "counts": {"docs": docs, "sections": sections,
                       "skipped": skipped, "failed": failed,
                       "not_modified": not_modified},
            "versions": versions,
        })
    updated = max([u for u in updated_candidates if u], default=None) \
        or iso_z(fallback_now or now_utc())
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": updated,
        "snippet_max_chars": SNIPPET_MAX,
        "distribution": distribution,
        "sources": sources,
    }


def write_catalog(root, allowlist, hosts_state=None, fallback_now=None):
    cat = build_catalog(root, allowlist, fallback_now=fallback_now,
                        hosts_state=hosts_state)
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


def load_pending_gone(root):
    """Two-strike 404/410 state: {_state/pending-gone.json shape}.
    Missing/unreadable file means no pending strikes."""
    p = Path(root) / "_state" / "pending-gone.json"
    if p.exists():
        try:
            data = read_json(p)
            if isinstance(data, dict) and isinstance(data.get("sources"), dict):
                return data
        except Exception:
            pass
    return {"schema_version": 1, "updated_at": None, "sources": {}}


def save_pending_gone(root, state, at=None):
    state["schema_version"] = 1
    state["updated_at"] = iso_z(at or now_utc())
    state.setdefault("sources", {})
    write_json(Path(root) / "_state" / "pending-gone.json", state)


def prune_pending_gone(pending_by_source, source_id, kept_records):
    """Drop strikes for pages no longer in the kept snapshot
    (e.g. removed by removals.json at build time)."""
    entry = pending_by_source.get(source_id) or {}
    if not entry:
        return pending_by_source
    by_canonical = collections.defaultdict(list)
    for r in kept_records:
        by_canonical[r.get("canonical_url")].append(r)
    live_keys = set()
    for recs in by_canonical.values():
        live_keys |= _record_page_keys(recs)
    kept = {k: v for k, v in entry.items()
            if k in live_keys or set(v.get("keys") or []) & live_keys}
    out = dict(pending_by_source)
    out[source_id] = kept
    return out


def load_conditional_state(root):
    """Per-page conditional-GET validators: {_state/conditional.json
    shape} sources.<sid>.<page_key> -> {etag, last_modified,
    final_url, canonical_url, updated_at}. Validators only -- never
    a body, HTML, or full text. Missing/unreadable = no state."""
    p = Path(root) / "_state" / "conditional.json"
    if p.exists():
        try:
            data = read_json(p)
            if isinstance(data, dict) and isinstance(data.get("sources"), dict):
                return data
        except Exception:
            pass
    return {"schema_version": 1, "updated_at": None, "sources": {}}


def save_conditional_state(root, state, at=None):
    state["schema_version"] = 1
    state["updated_at"] = iso_z(at or now_utc())
    state.setdefault("sources", {})
    write_json(Path(root) / "_state" / "conditional.json", state)


def _conditional_link_filter(cfg, eff):
    """Predicate for persisting outlinks in conditional state:
    in-scope (allowlist host + profile include prefixes, not
    profile-excluded) absolute URLs only."""
    hosts_set = {normalize_host(h, True) for h in cfg.get("hosts", [])}
    inc = (eff.get("scope") or {}).get("include_path_prefixes") or \
        (cfg.get("path_prefixes") or ["/"])
    pats = (eff.get("scope") or {}).get("exclude_path_patterns") or []

    def _ok(u):
        p = urlsplit(u)
        if host_of(u, True) not in hosts_set:
            return False
        if not url_matches_prefix(u, inc):
            return False
        path = p.path or "/"
        return not any(fnmatch.fnmatchcase(path, pat) for pat in pats)
    return _ok


def merge_conditional_updates(existing, updates, kept_records, at_iso,
                              link_filter=None):
    """Fold one source's conditional updates into its stored state
    and prune entries whose page is no longer in the kept snapshot.
    Entries with neither validator are dropped (the server stopped
    sending validators; there is nothing to condition on). When a
    link_filter is given, stored outlinks are normalised to
    in-scope URLs, capped at 50 per page."""
    merged_keys = set()
    for r in kept_records or []:
        merged_keys |= _record_page_keys([r])

    def _norm_entry(v):
        nv = dict(v)
        if link_filter is not None and nv.get("links") is not None:
            nv["links"] = [u for u in nv.get("links") or []
                           if link_filter(u)][:50]
        return nv

    out = {}
    for k, v in (existing or {}).items():
        if isinstance(v, dict):
            out[k] = _norm_entry(v)
    for k, v in (updates or {}).items():
        if isinstance(v, dict) and (v.get("etag") or v.get("last_modified")):
            nv = _norm_entry(v)
            nv["updated_at"] = at_iso
            out[k] = nv
        else:
            out.pop(k, None)
    pruned = {}
    for k, v in out.items():
        canon = page_key(str(v.get("canonical_url"))) if v.get("canonical_url") else ""
        final = page_key(str(v.get("final_url"))) if v.get("final_url") else ""
        if k in merged_keys or canon in merged_keys or final in merged_keys:
            pruned[k] = v
    return pruned


def _filter_conditional_to_snapshot(conditional, existing_records):
    """Keep only conditional-GET entries whose page is present in
    the prior snapshot (by fetched key or entry canonical/final).
    A 304 for a page with no prior records cannot be retained, so
    such pages must be fetched unconditionally instead."""
    cond = conditional or {}
    if not cond:
        return {}
    keys = set()
    for r in existing_records or []:
        keys |= _record_page_keys([r])
    if not keys:
        return {}
    out = {}
    for k, v in cond.items():
        if not isinstance(v, dict):
            continue
        canon = page_key(str(v.get("canonical_url"))) if v.get("canonical_url") else ""
        final = page_key(str(v.get("final_url"))) if v.get("final_url") else ""
        if k in keys or canon in keys or final in keys:
            out[k] = v
    return out


_COOLDOWN_HOURS = [6, 24, 72, 168]


def update_hosts_state(state, cfg, crawl_result, at_dt):
    """Fingerprints only on per-host success; health always (DESIGN §5.5).
    Retry-After (when present, on 429/5xx/robots responses) raises
    the bounded-backoff cooldown and is honoured even when the host
    was not stopped (e.g. a single 500); cooldown is clamped to
    7 days. Hosts that were not contacted at all this run (paused /
    in cooldown / never reached) keep their failure count and any
    active cooldown unchanged."""
    at = iso_z(at_dt)
    hosts = state.setdefault("hosts", {})
    robots = crawl_result.get("robots") or {}
    stopped = crawl_result.get("stopped") or {}
    fps = crawl_result.get("fingerprints") or {}
    retry_after = crawl_result.get("retry_after") or {}
    for raw_host in cfg.get("hosts", []):
        hk = normalize_host(raw_host, True)
        entry = hosts.setdefault(hk, {"fingerprints": {}, "robots": {},
                                      "health": {}})
        entry.setdefault("fingerprints", {})
        entry.setdefault("health", {})
        rinfo = robots.get(hk)
        if rinfo:
            ttl_seconds = rinfo.get("ttl_seconds")
            if ttl_seconds is None:
                ttl_seconds = ROBOTS_TTL_MAX_SECONDS
            ttl_seconds = max(0, min(ROBOTS_TTL_MAX_SECONDS, int(ttl_seconds)))
            fetched_at = rinfo.get("fetched_at") or at
            expires_at = rinfo.get("expires_at")
            if not expires_at:
                fdt = _parse_iso_z(fetched_at) or at_dt
                expires_at = iso_z(fdt + timedelta(seconds=ttl_seconds))
            entry["robots"] = {
                "fetched_at": fetched_at,
                "http_status": rinfo.get("http_status"),
                "sha256": rinfo.get("sha256"),
                "policy": rinfo.get("policy"),
                "ttl_seconds": ttl_seconds,
                "ttl_hours": ttl_seconds / 3600.0,
                "expires_at": expires_at,
                "rules": rinfo.get("rules"),
            }
        if rinfo is None and hk not in stopped:
            # Not contacted this run: do not count a failure, do not
            # extend cooldown. (Paused/cooldown hosts land here.)
            entry["health"]["last_checked_at"] = at
            continue
        # A future Retry-After (429, 5xx — including a single 500 that
        # did not stop the host — or a robots response) must survive
        # the success update: it raises the cooldown (bounded
        # backoff, <=7 days) and is not cleared until it expires and
        # a later run succeeds without one.
        ra_raw = retry_after.get(hk)
        ra_dt = _parse_iso_z(ra_raw) if isinstance(ra_raw, str) else ra_raw
        if ra_dt is not None and ra_dt.tzinfo is None:
            ra_dt = ra_dt.replace(tzinfo=timezone.utc)
        ra_future = ra_dt is not None and ra_dt > at_dt
        robots_ok = bool(rinfo and rinfo.get("available"))
        success = bool(robots_ok and hk not in stopped and not ra_future)
        health = entry["health"]
        health["last_checked_at"] = at
        if robots_ok and hk not in stopped:
            if rinfo.get("sha256") is not None:
                entry["fingerprints"]["robots_sha256"] = rinfo.get("sha256")
            for k, v in (fps.get(hk) or {}).items():
                if v is not None:
                    entry["fingerprints"][k] = v
        if success:
            health.update({"last_success_at": at, "last_status": "ok",
                           "consecutive_failures": 0, "cooldown_until": None,
                           "paused": False, "pause_reason": None})
        else:
            n = int(health.get("consecutive_failures") or 0) + 1
            if rinfo and not rinfo.get("available"):
                reason = "robots_unavailable"
            elif hk in stopped:
                reason = stopped[hk]
            elif ra_future:
                reason = "retry_after"
            else:
                reason = "failed"
            hours = _COOLDOWN_HOURS[min(n - 1, len(_COOLDOWN_HOURS) - 1)]
            cooldown_until = at_dt + timedelta(hours=hours)
            if ra_dt is not None:
                cooldown_until = max(cooldown_until, ra_dt)
            cap = at_dt + timedelta(days=7)
            if cooldown_until > cap:
                cooldown_until = cap
            health.update({
                "last_status": reason,
                "consecutive_failures": n,
                "cooldown_until": iso_z(cooldown_until),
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
    # P1 profiles: resolve every source's effective profile and
    # surface guardrail violations (unknown keys, loosened caps,
    # allowlist/license overrides, legacy caps above global).
    if allowlist.get("schema_version") not in (1, 2):
        errors.append("allowlist schema_version not in (1, 2): %r"
                      % (allowlist.get("schema_version"),))
    if allowlist.get("snippet_max_chars", SNIPPET_MAX) != SNIPPET_MAX:
        errors.append("allowlist snippet_max_chars != 240 (hard cap)")
    _expected_profiles = {}
    try:
        _defaults_eff = normalized_defaults(allowlist.get("defaults"))
    except Exception as _ex:
        _defaults_eff = normalized_defaults(None)
        errors.append("allowlist defaults invalid: %s" % _ex)
    for _sid, _cfg in cfgs.items():
        try:
            _eff = _effective_with_defaults(_cfg, _defaults_eff)
            _pid = compute_profile_id(_eff)
            _expected_profiles[_sid] = (_eff, _pid)
            for _le in legacy_guardrail_errors(_cfg, _defaults_eff):
                errors.append("%s: %s" % (_sid, _le))
        except Exception as _ex:
            errors.append("%s: invalid profile: %s" % (_sid, _ex))
    _expected_distribution = resolve_distribution(allowlist)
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
        robots_meta = entry.get("robots") or {}
        ttl_s = robots_meta.get("ttl_seconds")
        if ttl_s is None and robots_meta.get("ttl_hours") is not None:
            try:
                ttl_s = float(robots_meta["ttl_hours"]) * 3600
            except Exception:
                ttl_s = None
        if ttl_s is not None and ttl_s > ROBOTS_TTL_MAX_SECONDS:
            errors.append("hosts.json %s: robots ttl exceeds 24h" % hk)
    # pending-gone (two-strike 404/410) state, when present.
    pending_path = root / "_state" / "pending-gone.json"
    if pending_path.exists():
        try:
            pending_data = read_json(pending_path)
            if pending_data.get("schema_version") != 1 \
                    or not isinstance(pending_data.get("sources"), dict):
                errors.append("pending-gone.json: bad header")
            else:
                for _sid, entries in pending_data["sources"].items():
                    if not isinstance(entries, dict):
                        errors.append("pending-gone.json %s: bad entries" % _sid)
                        continue
                    for _k, _e in entries.items():
                        if not isinstance(_e, dict) \
                                or not isinstance(_e.get("count"), int) \
                                or _e.get("count") < 1 \
                                or _e.get("status") not in (404, 410):
                            errors.append("pending-gone.json %s %s: bad strike"
                                          % (_sid, _k))
        except Exception as _ex:
            errors.append("pending-gone.json unreadable: %s" % _ex)
    # conditional-GET state (validators only), when present.
    conditional_path = root / "_state" / "conditional.json"
    if conditional_path.exists():
        try:
            _cond_data = read_json(conditional_path)
            if _cond_data.get("schema_version") != 1 \
                    or not isinstance(_cond_data.get("sources"), dict):
                errors.append("conditional.json: bad header")
            else:
                for _sid2, _entries in _cond_data["sources"].items():
                    if not isinstance(_entries, dict):
                        errors.append("conditional.json %s: bad entries" % _sid2)
                        continue
                    for _k2, _e2 in _entries.items():
                        if not isinstance(_e2, dict) \
                                or set(_e2) & PROHIBITED_FIELDS \
                                or set(_e2) - {"etag", "last_modified",
                                               "final_url", "canonical_url",
                                               "links", "updated_at"} \
                                or not (_e2.get("etag") or _e2.get("last_modified")) \
                                or len(str(_e2.get("etag") or "")) > 512 \
                                or len(str(_e2.get("last_modified") or "")) > 128 \
                                or ("links" in _e2 and (
                                    not isinstance(_e2.get("links"), list)
                                    or len(_e2["links"]) > 256
                                    or any(not isinstance(x, str) or len(x) > 2048
                                           for x in _e2["links"]))):
                            errors.append("conditional.json %s %s: bad entry"
                                          % (_sid2, _k2))
        except Exception as _ex:
            errors.append("conditional.json unreadable: %s" % _ex)
    # S1 candidate pool (operational state, when present): metadata
    # only -- shape/status/license checks plus a recursive
    # prohibited-field scan (no bodies/snippets/HTML anywhere).
    candidates_path = root / "_state" / "candidates.json"
    if candidates_path.exists():
        try:
            _cand_data = read_json(candidates_path)
            if _cand_data.get("schema_version") != 1 \
                    or not isinstance(_cand_data.get("candidates"), list):
                errors.append("candidates.json: bad header")
            else:
                _allowed_status = {"candidate", "trial", "active",
                                   "quarantined", "rejected", "demoted"}

                def _scan_prohibited(obj):
                    # Candidate cards are metadata only: the record
                    # forbidden-field list plus `snippet` itself.
                    forbidden = PROHIBITED_FIELDS | {"snippet"}
                    if isinstance(obj, dict):
                        if set(obj) & forbidden:
                            return True
                        return any(_scan_prohibited(v) for v in obj.values())
                    if isinstance(obj, list):
                        return any(_scan_prohibited(v) for v in obj)
                    return False

                if _scan_prohibited(_cand_data):
                    errors.append("candidates.json: prohibited field present")
                _seen_hosts = set()
                for _card in _cand_data["candidates"]:
                    if not isinstance(_card, dict) \
                            or _card.get("status") not in _allowed_status \
                            or not _card.get("host") \
                            or _card.get("license_status") not in (
                                "declared", "unknown") \
                            or (_card.get("license") or {}).get("attribution") in (None, ""):
                        errors.append("candidates.json: bad card %r"
                                      % (_card.get("candidate_id"),))
                        continue
                    if _card["host"] in _seen_hosts:
                        errors.append("candidates.json: duplicate host %s"
                                      % _card["host"])
                    _seen_hosts.add(_card["host"])
                    for _when in (_card.get("first_seen_at"),
                                  _card.get("last_seen_at")):
                        if _when is not None and _parse_iso_z(_when) is None:
                            errors.append("candidates.json: bad timestamp %r"
                                          % (_when,))
                    _trial = _card.get("trial")
                    if isinstance(_trial, dict):
                        for _when in (_trial.get("started_at"),
                                      _trial.get("expires_at")):
                            if _when is not None and _parse_iso_z(_when) is None:
                                errors.append("candidates.json: bad trial timestamp")
                    _quar = _card.get("quarantine")
                    if isinstance(_quar, dict):
                        for _when in (_quar.get("since"), _quar.get("until")):
                            if _when is not None and _parse_iso_z(_when) is None:
                                errors.append("candidates.json: bad quarantine timestamp")
        except Exception as _ex:
            errors.append("candidates.json unreadable: %s" % _ex)
    catalog_path = root / "catalog.json"
    if not catalog_path.exists():
        return errors + ["catalog.json missing"], warnings
    catalog = read_json(catalog_path)
    if catalog.get("schema_version") != SCHEMA_VERSION:
        errors.append("catalog schema_version != %d" % SCHEMA_VERSION)
    if catalog.get("snippet_max_chars") != SNIPPET_MAX:
        errors.append("catalog snippet_max_chars != 240")
    if catalog.get("distribution") != _expected_distribution:
        errors.append("catalog distribution mismatch: %r != %r"
                      % (catalog.get("distribution"), _expected_distribution))
    cat_ids = set()
    for src in catalog.get("sources", []):
        sid = src.get("id")
        cat_ids.add(sid)
        if sid not in cfgs:
            errors.append("catalog source %s not in allowlist" % sid)
            continue
        cfg = cfgs[sid]
        if src.get("manifest") != "sources/%s/manifest.json" % sid:
            errors.append("%s: catalog manifest path mismatch" % sid)
        spath = root / "sources" / sid / "source.json"
        if not spath.exists():
            errors.append("%s: source.json missing" % sid)
        else:
            try:
                if read_json(spath) != cfg:
                    errors.append("%s: source.json mirror mismatch" % sid)
            except Exception as _ex:
                errors.append("%s: source.json unreadable: %s" % (sid, _ex))
        mpath = root / src.get("manifest", "")
        if not mpath.exists():
            errors.append("%s: manifest missing" % sid)
            continue
        if sha256_hex(mpath.read_bytes()) != src.get("manifest_sha256"):
            errors.append("%s: manifest_sha256 mismatch" % sid)
        man = read_json(mpath)
        if man.get("schema_version") != SCHEMA_VERSION or man.get("source_id") != sid:
            errors.append("%s: bad manifest header" % sid)
        _exp_prof = _expected_profiles.get(sid)
        if _exp_prof is not None:
            _eeff, _epid = _exp_prof
            if man.get("profile_id") != _epid or man.get("profile") != _eeff:
                errors.append("%s: manifest profile/profile_id mismatch" % sid)
            if src.get("profile_id") != _epid:
                errors.append("%s: catalog profile_id mismatch" % sid)
        if man.get("distribution") != _expected_distribution:
            errors.append("%s: manifest distribution mismatch" % sid)
        _cat_docs = _cat_sections = _cat_skipped = _cat_failed = _cat_notmod = 0
        for v in man.get("versions", []):
            counts = v.get("counts") or {}
            _vstats = v.get("stats") or {}
            _cat_docs += int(_vstats.get("docs", 0))
            _cat_sections += int(_vstats.get("sections", 0))
            _cat_skipped += int(counts.get("skipped", 0))
            _cat_failed += int(counts.get("failed", 0))
            _cat_notmod += int(counts.get("not_modified", 0))
            if _exp_prof is not None and v.get("profile_id") != _exp_prof[1]:
                errors.append("%s: version profile_id mismatch" % sid)
            if v.get("index_schema") != INDEX_SCHEMA:
                errors.append("%s: version index_schema != %d"
                              % (sid, INDEX_SCHEMA))
            _ret = v.get("retention")
            if not isinstance(_ret, dict) \
                    or any(k not in _ret for k in DEFAULT_RETENTION):
                errors.append("%s: manifest retention missing/incomplete" % sid)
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
                errs = validate_record(r, cfg, hosts_norm, removals,
                                       expected_profile=_exp_prof)
                for e in errs:
                    errors.append("%s id=%s: %s" % (sid, r.get("id"), e))
                # PII gate (P0): any email/contact pattern in stored
                # fields is an error, not a warning (zero tolerance).
                field_texts = {
                    "title": str(r.get("title", "")),
                    "heading": str(r.get("heading", "")),
                    "snippet": str(r.get("snippet", "")),
                    "heading_path": " ".join(str(x) for x in (r.get("heading_path") or [])),
                    "url": str(r.get("url", "")),
                }
                for field, txt in field_texts.items():
                    if contains_pii(txt):
                        errors.append("%s id=%s: email/contact pattern in %s"
                                      % (sid, r.get("id"), field))
                    for pat in SECRET_PATTERNS:
                        if pat.search(txt):
                            errors.append("%s id=%s: secret-like pattern in %s"
                                          % (sid, r.get("id"), field))
            # A robots_unavailable-only crawl must not *fetch* records;
            # records may still be present when the manifest retention
            # accounting explains them as retained prior-snapshot pages.
            if any(e.get("reason") == "robots_unavailable" for e in v.get("skipped", [])) \
                    and counts.get("fetched", 0) == 0 and all_records:
                ret = v.get("retention") or {}
                retained_secs = (int(ret.get("retained_transient_sections", 0))
                                 + int(ret.get("retained_not_attempted_sections", 0))
                                 + int(ret.get("retained_not_modified_sections", 0))
                                 + int(ret.get("retained_pending_gone_sections", 0)))
                if retained_secs < len(all_records):
                    errors.append("%s: records present despite robots_unavailable-only crawl" % sid)
        _expected_counts = {"docs": _cat_docs, "sections": _cat_sections,
                            "skipped": _cat_skipped, "failed": _cat_failed,
                            "not_modified": _cat_notmod}
        if src.get("counts") != _expected_counts:
            errors.append("%s: catalog counts mismatch %s != manifest %s"
                          % (sid, src.get("counts"), _expected_counts))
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


def validate_record(r, cfg, hosts_norm, removals, expected_profile=None):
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
    if r.get("schema_version") != SCHEMA_VERSION:
        errs.append("schema_version != %d" % SCHEMA_VERSION)
    if expected_profile is None:
        try:
            expected_profile = profile_and_id(cfg)
        except Exception as _ex:
            errs.append("profile unresolvable: %s" % _ex)
            expected_profile = (None, None)
    _eff_exp, _pid_exp = expected_profile
    if _pid_exp is not None and r.get("profile_id") != _pid_exp:
        errs.append("profile_id mismatch (expected %s)" % _pid_exp)
    _snip_cap = SNIPPET_MAX
    if _eff_exp:
        _snip_cap = min(int(((_eff_exp.get("extraction") or {}).get(
            "snippet_max_chars") or SNIPPET_MAX)), SNIPPET_MAX)
    if len(r["snippet"]) > _snip_cap or r["snippet_chars"] != len(r["snippet"]):
        errs.append("snippet bound/chars mismatch")
    if len(r["title"]) > 300:
        errs.append("title >300")
    if len(r["heading"]) > 120 or len(r["heading_path"]) > MAX_HEADING_PATH \
            or any(len(h) > 120 for h in r["heading_path"]):
        errs.append("heading/heading_path bound")
    if not r["robots_allowed"] or r["noindex"] or r["noarchive"]:
        errs.append("robots/noindex/noarchive invariant")
    for _f in ("title", "heading", "snippet"):
        if contains_pii(str(r.get(_f, ""))):
            errs.append("email/contact pattern in %s" % _f)
    if any(contains_pii(str(x)) for x in (r.get("heading_path") or [])):
        errs.append("email/contact pattern in heading_path")
    if r["license"] != cfg["license"]:
        errs.append("license mismatch with allowlist")
    for u in (r["url"], r["canonical_url"]):
        if not u:
            continue
        if host_of(u, True) not in hosts_norm:
            errs.append("host not in allowlist: %s" % u)
        if not url_matches_prefix(u, cfg.get("path_prefixes") or ["/"]):
            errs.append("path prefix mismatch: %s" % u)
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


def normalize_query(query):
    return unicodedata.normalize("NFKC", query or "").strip()


def tokenize_query(query):
    """NFKC-normalize, then split on whitespace/punctuation.

    Word characters (letters incl. CJK, digits, underscore) plus `%`
    and `\\` are kept inside a token so LIKE-escaping remains
    observable for wildcard characters; quotes/brackets/markup
    punctuation act as separators and are dropped. This makes a
    quoted query like `"Python asyncio"` tokenize to
    [Python, asyncio] instead of one literal phrase."""
    q = normalize_query(query)
    return re.findall(r"[\w%\\]+", q, flags=re.UNICODE)


def _fts_phrase(token):
    return '"' + token.replace('"', '""') + '"'


def _like_escape(token):
    return (token.replace("\\", "\\\\")
                 .replace("%", "\\%")
                 .replace("_", "\\_"))


def _diversify_results(results, limit, per_page=1):
    """Collapse sections per page (URL without fragment) in a
    ranked result list (P1 search refinement): a section index
    otherwise lets one long page flood the whole top-k (observed
    live on MDN's Cascade layers page for "CSS cascade" and on
    RFC info pages for "<topic> RFC" queries). Order is preserved;
    at most `per_page` sections per page are kept, so a top-k
    list spans up to k distinct pages. Deeper sections of a page
    remain available via `read` on the page URL."""
    out, counts = [], collections.Counter()
    for res in results:
        page = (res.get("url") or "").split("#", 1)[0]
        if counts[page] >= per_page:
            continue
        counts[page] += 1
        out.append(res)
        if len(out) >= limit:
            break
    return out


def search_records(records, query, limit=5, source=None, lang=None,
                   version=None):
    """Local search contract (SCHEMA.md): NFKC-normalize, tokenize on
    whitespace/punctuation, multi-term AND (each term a quoted FTS5
    trigram phrase, BM25 weights title10/heading8/path5/snippet1),
    OR fallback when AND yields 0, then an escaped-LIKE fallback
    (AND, then OR) which also serves <3-char tokens (e.g. 2-char
    CJK) that trigram cannot match. source/lang/version filters
    apply at every stage. Deterministic: FTS by BM25 rank then id;
    LIKE by weighted occurrence score then id. Results collapse
    to at most one section per page (P1) so one long page cannot
    flood the top-k."""
    limit = max(1, min(int(limit or 5), 10))
    tokens = tokenize_query(query)
    if not tokens:
        return []
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE docs (doc_rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,"
        " url TEXT NOT NULL, title TEXT NOT NULL, heading TEXT NOT NULL,"
        " heading_path TEXT NOT NULL, snippet TEXT NOT NULL, source TEXT NOT NULL,"
        " version TEXT NOT NULL, lang TEXT NOT NULL, fetched_at TEXT NOT NULL,"
        " license_json TEXT NOT NULL, profile_id TEXT NOT NULL,"
        " snapshot_sha256 TEXT NOT NULL)")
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
                     str(r.get("profile_id") or ""),
                     sha256_hex(r["id"])))
    conn.executemany("INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('integrity-check')")
    results = []

    def to_result(row, hit_snippet=None, score=0):
        (_rowid, rid, url, title, heading, hpath, snippet, src, ver, lang_,
         fetched, lic, pid) = row
        return {"id": rid, "url": url, "title": title, "heading": heading,
                "heading_path": json.loads(hpath),
                "snippet": hit_snippet or snippet, "source": src,
                "version": ver, "lang": lang_, "fetched_at": fetched,
                "license": json.loads(lic), "profile_id": pid or None,
                "score": score}

    cols = ("d.doc_rowid, d.id, d.url, d.title, d.heading, d.heading_path,"
            " d.snippet, d.source, d.version, d.lang, d.fetched_at, d.license_json,"
            " d.profile_id")
    filter_sql = ""
    filter_params = []
    if source:
        filter_sql += " AND d.source = ?"
        filter_params.append(source)
    if lang:
        filter_sql += " AND d.lang = ?"
        filter_params.append(lang)
    if version:
        filter_sql += " AND d.version = ?"
        filter_params.append(version)

    def run_fts(match_expr):
        sql = ("SELECT %s, bm25(docs_fts, 10.0, 8.0, 5.0, 1.0) AS rank,"
               " snippet(docs_fts, -1, '<b>', '</b>', '...', 24) AS hit"
               " FROM docs_fts JOIN docs AS d ON d.doc_rowid = docs_fts.rowid"
               " WHERE docs_fts MATCH ?" % cols)
        sql += filter_sql
        sql += " ORDER BY rank, d.id LIMIT ?"
        # Over-fetch so per-page diversification can backfill.
        params = [match_expr] + filter_params + [min(100, limit * 10)]
        out = []
        try:
            for row in conn.execute(sql, params).fetchall():
                out.append(to_result(row[:-2], row[-1], round(row[-2], 6)))
        except sqlite3.Error:
            return []
        return _diversify_results(out, limit)

    def run_like(joiner):
        # One parenthesised (title/heading/path/snippet) group per
        # token, combined with AND or OR; every wildcard char in the
        # token is escaped and matched literally via ESCAPE '\'.
        groups, params = [], []
        for tok in tokens:
            pat = "%" + _like_escape(tok) + "%"
            groups.append("(d.title LIKE ? ESCAPE '\\' OR d.heading LIKE ? ESCAPE '\\'"
                          " OR d.heading_path LIKE ? ESCAPE '\\' OR d.snippet LIKE ? ESCAPE '\\')")
            params.extend([pat, pat, pat, pat])
        sql = ("SELECT %s FROM docs AS d WHERE (%s)%s"
               % (cols, (" %s " % joiner).join(groups), filter_sql))
        fetched = conn.execute(sql, params + filter_params).fetchall()
        scored = []
        low_tokens = [t.lower() for t in tokens]
        for row in fetched:
            res = to_result(row)
            hay = ((res["title"] or "").lower(), (res["heading"] or "").lower(),
                   " ".join(res["heading_path"]).lower(),
                   (res["snippet"] or "").lower())
            score = 0
            for tok in low_tokens:
                score += (10 * hay[0].count(tok) + 8 * hay[1].count(tok)
                          + 5 * hay[2].count(tok) + 1 * hay[3].count(tok))
            scored.append(((-score, res["id"]), res))
        scored.sort(key=lambda x: x[0])
        out = []
        for (neg, _rid), res in scored:
            res["score"] = -neg
            out.append(res)
        return _diversify_results(out, limit)

    if all(len(t) >= 3 for t in tokens):
        results = run_fts(" AND ".join(_fts_phrase(t) for t in tokens))
        if not results and len(tokens) > 1:
            results = run_fts(" OR ".join(_fts_phrase(t) for t in tokens))
    if not results:
        results = run_like("AND")
    if not results and len(tokens) > 1:
        results = run_like("OR")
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
    try:
        workers = resolve_crawl_workers(getattr(args, "workers", None),
                                        len(selected), environ=os.environ)
    except ValueError as ex:
        print("error: --workers: %s" % ex, file=sys.stderr)
        return 2
    hosts_state = load_hosts_state(root)
    pending_state = load_pending_gone(root)
    conditional_state = load_conditional_state(root)
    _distribution = resolve_distribution(allowlist)
    # One run timestamp for the whole crawl: every source's clocks,
    # host-health updates, pending strikes, manifest built_at and
    # saved _state updated_at derive from it, so the published tree
    # does not depend on worker count or completion order. Fetched
    # pages get fetched_at from their source's deterministic clock
    # (run_dt + per-source call sequence; see _source_run_clock).
    run_dt = now_utc()
    summary = {"sources": {}, "workers": workers,
               "run_at": iso_z(run_dt)}
    exit_code = 0
    # Phase 1 (parallel, no writes): crawl each source independently.
    # All fetchers share one _HostRateState so the per-host delay
    # invariant holds across workers; each source still builds its
    # own RealFetcher from its own effective budget.
    rate_state = _HostRateState()

    def _make_fetcher(cfg):
        _eff0, _pid0 = profile_and_id(cfg, allowlist=allowlist)
        _b0 = _eff0["budget"]
        base = RealFetcher(timeout=int(_b0.get("timeout_seconds", 18)),
                           max_bytes=int(_b0.get("max_response_bytes", 2000000)))
        return RateLimitedFetcher(
            base, default_delay=float(_b0.get("delay_seconds", 1.0)),
            host_state=rate_state)

    def _clock_for(cfg):
        return _source_run_clock(run_dt)

    try:
        outcomes = crawl_selected_sources(
            selected, fetcher_factory=_make_fetcher, workers=workers,
            removals=removals, hosts_state=hosts_state,
            conditional_by_source=(conditional_state.get("sources") or {}),
            allowlist=allowlist,
            limit_pages=getattr(args, "limit_pages", None),
            force_unpause=getattr(args, "force_unpause", False),
            root=root, clock_factory=_clock_for)
    except KeyboardInterrupt:
        # Nothing has been written yet (phase 1 is in-memory only);
        # pending futures were cancelled by crawl_selected_sources.
        print("crawl interrupted; no shards, manifests or state "
              "were written", file=sys.stderr)
        return 130
    # Phase 2 (single-threaded, source-id order): host health,
    # retention, shrink gate, shards/manifests and every shared
    # _state merge. One source's error/gate failure is recorded and
    # skipped here exactly as in the serial crawler; it never
    # blocks or aborts the remaining sources.
    for outcome in outcomes:
        cfg = outcome["cfg"]
        sid = cfg["id"]
        write_source_json(root, cfg)
        if outcome["error"] is not None:
            if outcome.get("traceback"):
                sys.stderr.write(outcome["traceback"])
            summary["sources"][sid] = {"error": outcome["error"]}
            exit_code = 3
            continue
        result = outcome["result"]
        existing = outcome["existing"]
        # Host health is updated (and persisted at end of run) even
        # when the shrink gate below rejects this source's data.
        update_hosts_state(hosts_state, cfg, result, run_dt)
        try:
            combined, retention_info, new_pending = apply_retention(
                existing, result,
                pending_gone=(pending_state.get("sources") or {}).get(sid),
                now_iso=iso_z(run_dt))
            # Persisted even when the shrink gate below rejects this
            # source's data (like host health): the strike was
            # observed this run and counts toward confirmation.
            pending_state.setdefault("sources", {})[sid] = new_pending
            merged1, _diff1 = merge_records(existing, combined)
            merged_clean, clean_info = clean_records(merged1)
            # Migrate retained legacy records onto schema v2 (this
            # is a one-time, count-preserving transform).
            merged_migrated, _mig_changed = migrate_records(
                merged_clean, result.get("profile"), result.get("profile_id"))
            merged, diff = merge_records(existing, merged_migrated)
        except Exception as ex:
            sys.stderr.write(traceback.format_exc())
            summary["sources"][sid] = {"error": str(ex)}
            exit_code = 3
            continue
        retention_info = dict(retention_info)
        retention_info.update(clean_info)
        gate_errors = evaluate_shrink_gate(
            existing, merged, result, retention_info=retention_info,
            allow_shrink=getattr(args, "allow_shrink", False))
        if gate_errors:
            summary["sources"][sid] = {"error": "; ".join(gate_errors),
                                       "counts": result["counts"],
                                       "retention": retention_info}
            exit_code = 3
            continue
        ids = [r["id"] for r in merged]
        if len(ids) != len(set(ids)):
            summary["sources"][sid] = {"error": "duplicate record ids"}
            exit_code = 3
            continue
        files, stats = write_shards(root, sid, cfg.get("version", "current"), merged)
        built_at = iso_z(run_dt)
        crawl_info = {"fetched_from": result["fetched_from"],
                      "fetched_to": result["fetched_to"],
                      "requests": result["requests"],
                      "limit_pages": args.limit_pages,
                      "partial": bool(args.limit_pages is not None),
                      "discovery": result.get("discovery") or {}}
        man = build_manifest(
            cfg, files, stats, crawl_info, diff, result["counts"],
            result["skipped_counter"], result["failed_counter"],
            result["skipped_items"], result["failed_items"],
            result["stop_reasons"],
            result["skipped_counter"].get("removed_by_removals", 0),
            built_at, built_at, git_head(root),
            noheadings=result["noheadings_fallback"],
            retention=retention_info,
            profile=result.get("profile"), profile_id=result.get("profile_id"),
            distribution=_distribution)
        # Conditional-GET validators persist only on a gated,
        # written snapshot (fingerprint semantics, DESIGN §5.5).
        conditional_state.setdefault("sources", {})[sid] = \
            merge_conditional_updates(
                (conditional_state.get("sources") or {}).get(sid) or {},
                result.get("conditional") or {}, merged, built_at,
                link_filter=_conditional_link_filter(
                    cfg, result.get("profile") or {}))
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
                        and old_v.get("files") == new_v.get("files") \
                        and old_v.get("retention") == new_v.get("retention") \
                        and (old_v.get("crawl") or {}).get("discovery") == \
                            (new_v.get("crawl") or {}).get("discovery") \
                        and old_man.get("profile_id") == man.get("profile_id") \
                        and old_man.get("distribution") == man.get("distribution"):
                    man = old_man
            except Exception:
                pass
        write_json(mpath, man)
        summary["sources"][sid] = {
            "counts": result["counts"], "accounted": result["accounted"],
            "diff": diff, "stats": stats, "retention": retention_info,
            "skipped": result["skipped_counter"],
            "failed": result["failed_counter"],
            "not_modified": result["counts"].get("not_modified", 0),
            "discovery": result.get("discovery") or {},
            # S1 prospecting evidence for scripts/prospect.py
            # (URLs only; flows to crawl-latest.json / artifacts).
            "external_outlinks": result.get("external_outlinks") or [],
            "profile_id": result.get("profile_id"),
            "stopped": result["stopped"],
            "requests": result["requests"],
            "noheadings_fallback": result["noheadings_fallback"],
        }
    write_catalog(root, allowlist, hosts_state=hosts_state,
                  fallback_now=run_dt)
    save_hosts_state(root, hosts_state, at=run_dt)
    save_pending_gone(root, pending_state, at=run_dt)
    save_conditional_state(root, conditional_state, at=run_dt)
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
    pending_state = load_pending_gone(root)
    _pending_existed = (root / "_state" / "pending-gone.json").exists()
    _pending_changed = False
    conditional_state = load_conditional_state(root)
    _cond_existed = (root / "_state" / "conditional.json").exists()
    _cond_changed = False
    _distribution = resolve_distribution(allowlist)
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
        # Publish-time cleaning (PII redaction + Sphinx chrome purge
        # with meta-description transfer); idempotent.
        cleaned, clean_info = clean_records(kept)
        merged, diff = merge_records(kept, cleaned)
        # Schema v1 -> v2 migration (profile_id stamp + per-source
        # snippet cap); idempotent once migrated.
        _eff_b, _pid_b = profile_and_id(cfg, allowlist=allowlist)
        migrated, _mig_changed = migrate_records(merged, _eff_b, _pid_b)
        if _mig_changed:
            merged, diff = merge_records(kept, migrated)
        transformed = bool(removed_by_removals or clean_info.get("chrome_dropped_records")
                           or clean_info.get("pii_redacted_records")
                           or clean_info.get("meta_transferred_records")
                           or _mig_changed)
        if removed_by_removals:
            # count current records removed by removals as removed in diff
            diff = dict(diff)
            diff["removed"] = diff.get("removed", 0) + removed_by_removals
        files, stats = write_shards(root, sid, cfg.get("version", "current"), merged)
        removed_pages = len({r.get("canonical_url") for r in records} - {
            r.get("canonical_url") for r in kept}) if removed_by_removals else 0
        # Header migration to schema v2 (profile/distribution are
        # deterministic functions of the allowlist).
        man["schema_version"] = SCHEMA_VERSION
        man["profile_id"] = _pid_b
        man["profile"] = _eff_b
        man["distribution"] = _distribution
        man["snippet_max_chars"] = SNIPPET_MAX
        for v in man.get("versions", []):
            v["files"] = files
            v["profile_id"] = _pid_b
            v["index_schema"] = INDEX_SCHEMA
            _vc = dict(v.get("counts") or {})
            _vc.setdefault("not_modified", 0)
            v["counts"] = {"fetched": int(_vc.get("fetched", 0)),
                           "skipped": int(_vc.get("skipped", 0)),
                           "failed": int(_vc.get("failed", 0)),
                           "not_modified": int(_vc.get("not_modified", 0))}
            _vcrawl = dict(v.get("crawl") or {})
            _vcrawl.setdefault("discovery", {})
            _vcrawl["profile_id"] = _pid_b
            v["crawl"] = _vcrawl
            old_stats = v.get("stats") or {}
            old_stats.update(stats)
            old_stats["noheadings_fallback"] = old_stats.get("noheadings_fallback", 0)
            v["stats"] = old_stats
            v["snapshot_commit"] = git_head(root)
            # Consistent retention{} on every manifest: fill defaults,
            # preserve prior accounting, fold in this build's counts.
            _ret = dict(DEFAULT_RETENTION)
            _ret.update(v.get("retention") or {})
            if transformed:
                _ret.update(clean_info)
            if removed_by_removals:
                _ret["removed_policy_pages"] = \
                    int(_ret.get("removed_policy_pages", 0)) + removed_pages
                _ret["removed_policy_sections"] = \
                    int(_ret.get("removed_policy_sections", 0)) + removed_by_removals
            v["retention"] = _ret
            if transformed:
                v["diff"] = diff
                v["build_transform"] = clean_info
        _before_pending = (pending_state.get("sources") or {}).get(sid)
        pending_state["sources"] = prune_pending_gone(
            pending_state.get("sources") or {}, sid, merged)
        if pending_state["sources"].get(sid) != _before_pending:
            _pending_changed = True
        _before_cond = (conditional_state.get("sources") or {}).get(sid)
        if _before_cond:
            conditional_state.setdefault("sources", {})[sid] = \
                merge_conditional_updates(
                    _before_cond, {}, merged, iso_z(now_utc()),
                    link_filter=_conditional_link_filter(cfg, _eff_b))
            if conditional_state["sources"].get(sid) != _before_cond:
                _cond_changed = True
        if removed_by_removals:
            man["removals_applied"] = int(man.get("removals_applied", 0)) + removed_by_removals
        write_json(mpath, man)
    # Migrate legacy robots TTLs (>24h) in hosts state to the P0 cap.
    _hosts_changed = False
    for _hk, _entry in (hosts_state.get("hosts") or {}).items():
        _rob = _entry.get("robots") or {}
        _ttl_s = _rob.get("ttl_seconds")
        if _ttl_s is None and _rob.get("ttl_hours") is not None:
            try:
                _ttl_s = int(float(_rob["ttl_hours"]) * 3600)
            except Exception:
                _ttl_s = None
        if _ttl_s is not None and _ttl_s > ROBOTS_TTL_MAX_SECONDS:
            _rob["ttl_seconds"] = ROBOTS_TTL_MAX_SECONDS
            _rob["ttl_hours"] = ROBOTS_TTL_MAX_SECONDS / 3600.0
            _fdt = _parse_iso_z(_rob.get("fetched_at"))
            if _fdt is not None:
                _rob["expires_at"] = iso_z(_fdt + timedelta(seconds=ROBOTS_TTL_MAX_SECONDS))
            _entry["robots"] = _rob
            _hosts_changed = True
    if _hosts_changed:
        save_hosts_state(root, hosts_state)
    if _pending_existed and _pending_changed:
        save_pending_gone(root, pending_state)
    if _cond_existed and _cond_changed:
        save_conditional_state(root, conditional_state)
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
                             source=args.source,
                             lang=getattr(args, "lang", None),
                             version=getattr(args, "version", None))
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
    p.add_argument("--workers", type=int, default=None,
                   help="parallel source workers (host-parallel crawl; "
                        "default: $VERTICAL_INDEX_CRAWL_WORKERS or "
                        "min(#sources, %d); 1 = serial). Runtime only: "
                        "per-host rate limits and outputs are unchanged"
                        % DEFAULT_CRAWL_WORKERS_CAP)
    p.add_argument("--limit-pages", type=int, default=None)
    p.add_argument("--force-unpause", action="store_true")
    p.add_argument("--allow-shrink", action="store_true",
                   help="bypass the shrink/anomaly gate (operator override after review)")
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
    p.add_argument("--lang", default=None)
    p.add_argument("--version", default=None)
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=cmd_search)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
