#!/usr/bin/env python3
"""S1 auto-discovery (DESIGN §11.2): prospecting -> trial ->
auto-promotion for vertical-index. Stdlib only.

Pipeline (all state is metadata-only in _state/candidates.json --
no page bodies, snippets or HTML are ever stored there):

- ``discover`` builds an **unbounded candidate frontier**: every
  public host discovered from curated frontiers
  (``config/frontiers.json``), an optional operator seed list
  (``--seed-list``, one URL/domain per line or JSON), outbound
  links already observed by the crawl (per-run
  ``external_outlinks`` in the crawl summary / workflow
  artifacts, manifest ``allowlist_out`` items, stored
  conditional-GET links), an optional query-misses file (URLs
  only -- query text is never read into the card), and -- only
  with ``--fetch-signals`` -- each candidate's robots.txt plus an
  optional sitemap/llms.txt probe. Active allowlist sources are
  backfilled as ``manual_seed`` cards (deduplicated, never
  duplicated as new sources). **No discovered public host is
  excluded by category**: outbound-only cards get an automatically
  inferred seed URL + path prefix (link-cluster inference,
  ``auto_candidate`` observations) and stay queued for trial;
  docs-like/platform signals only affect *priority ordering*
  (platform/login/CDN-style hosts are deprioritised, never
  dropped), and the queue accumulates across runs, draining in
  automatic per-run trial batches (see ``trial --batch``). The
  only safety exclusions are non-public hosts (loopback/private/
  reserved/``.local``), non-http(s) targets, and ``removals.json``
  matches (permanent ``rejected``).
- ``trial`` runs a capped, robots fail-closed, >=1 req/s/host
  crawl of one candidate through the normal ``crawl_source``
  machinery (allowlist scope, removals, meta/X-Robots-Tag
  noindex/noarchive/nosnippet/max-snippet, CAPTCHA/401/403/429
  stop, PII redaction, <=240-char snippets). Trial records live
  in memory only: nothing is written to catalog/shards/manifests,
  and only aggregate quality numbers reach the candidate card.
  Quality covers extractable pages/sections, snippet/heading
  ratios, language, mosaic-budget impact (2400 chars / 24
  sections per page, DESIGN §3.6) and near-duplicate pages vs
  the published index (exact page_hash or SimHash Hamming <= 3).
- ``promote`` (dry-run unless ``--apply``) appends qualifying
  trial cards to ``config/allowlist.json`` as ordinary active
  source entries. Hard signal blocks, removals matches and
  quality failures never promote; ``license_status=unknown``
  alone never blocks (opt-out policy C, DESIGN §11.1.3) -- the
  card/license attribution (host fallback, never empty) is
  always carried into the generated entry.
- ``expire`` returns expired trials (14 d) and quarantines
  (30 d) to ``candidate`` for re-probing; ``demote`` removes
  auto-promoted sources on removals matches (and, with a
  fetcher, on definitive new signal blocks). Manual sources
  are never auto-demoted here.

There are deliberately **no size caps** anywhere: no limits on
candidate counts, index size, per-host/source/category totals,
or promotions per period. The only bounds are safety bounds on
a single trial crawl (pages/rate/bytes, as in the main crawler),
the **per-run operational trial batch** (``trial_batch_size`` /
``--batch``: how many queued hosts one scheduled run trials --
remainder stays queued for later runs, this is a throughput
knob, never a corpus cap), and hygiene bounds on *example* URL
lists stored in cards (counts are derived from the full
deduplicated observation lists, so nothing is hidden by the
examples cap).

Published schema stays v2: candidate metadata is operational
state (``_state/candidates.json``, schema_version 1), promoted
sources are plain v2 allowlist entries, and no record,
catalog, manifest or ``profile_id`` changes. See SCHEMA.md
"S1 auto-discovery" for the field reference and the deferred
v3 record fields.
"""
import argparse
import collections
import copy
import hashlib
import ipaddress
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crawler  # noqa: E402
import discovery as discovery_mod  # noqa: E402
from extract import (  # noqa: E402
    collapse_ws, contains_pii, expand_robots_directives, extract,
    parse_max_snippet, parse_robots_directives, redact_pii)
from urlnorm import display_url, host_of, normalize_host, normalize_url, page_key  # noqa: E402

CANDIDATES_SCHEMA = 1
FRONTIERS_SCHEMA = 1
SNIPPET_HARD_CAP = 240
EXAMPLE_URL_LIMIT = 20
SEED_LIMIT_ON_PROMOTE = 10
TRIAL_HARD_MAX_PAGES = 30
MOSAIC_DEFAULT_CHARS = 2400
MOSAIC_DEFAULT_SECTIONS = 24
STATUSES = ("candidate", "trial", "active", "quarantined",
            "rejected", "demoted")
# Best-effort TDM/AI opt-out header names (DESIGN §11.1.2): only
# these explicitly-named signals are treated as blocks; their
# absence proves nothing and is never recorded as permission.
TDM_HEADER_NAMES = ("content-usage", "tdm-reservation",
                    "x-tdm-reservation", "x-content-usage")
LOGIN_MARKERS = ("sign in to continue", "login to continue",
                 "log in to continue", "create an account to continue",
                 "sign up to continue", "please log in to continue",
                 "you must log in")
PAYWALL_MARKERS = ("subscribe to continue", "subscription required to read",
                   "continue reading with a subscription",
                   "subscribe to read this article")

DEFAULT_SETTINGS = {
    "trial_max_pages": 20,
    "trial_days": 14,
    "quarantine_days": 30,
    "trial_delay_seconds": 1.0,
    "trial_timeout_seconds": 18,
    "trial_max_response_bytes": 2000000,
    # Operational per-run trial batch (NOT a size/corpus cap):
    # a scheduled run trials at most this many queued hosts;
    # the rest remain queued for later runs. Operators raise it
    # freely; there is no cumulative candidate/promotion limit.
    "trial_batch_size": 5,
    "mosaic": {"page_snippet_budget_chars": MOSAIC_DEFAULT_CHARS,
               "max_sections_per_page": MOSAIC_DEFAULT_SECTIONS},
    "promotion": {
        "min_extractable_pages": 3,
        "min_extractable_ratio": 0.5,
        "min_snippet_ratio": 0.5,
        "min_heading_ratio": 0.3,
        "max_near_duplicate_ratio": 0.5,
        "max_mosaic_drop_ratio": 0.5,
        "min_score": 0.5,
    },
}


# ----------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------
def _now_iso(now_dt):
    return crawler.iso_z(now_dt)


def _parse_now(value):
    if not value:
        return crawler.now_utc()
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("--now must be YYYY-MM-DDTHH:MM:SSZ, got %r" % value)
    return dt.replace(tzinfo=timezone.utc)


def _is_public_host(host):
    """Reject loopback/private/reserved/localhost hosts: prospecting
    must never turn a stray link or misses-file entry into a fetch
    target on non-public addresses."""
    if not host or host == "localhost" or host.endswith(".local") \
            or host.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_reserved
                or ip.is_link_local or ip.is_multicast or ip.is_unspecified)


def _clean_url(url):
    """Normalized display URL for storage; PII-bearing URLs are
    redacted so an address can never leak into candidate state."""
    if not url:
        return ""
    u = display_url(url)
    if contains_pii(u):
        u = redact_pii(u)
    return u


def slugify_source_id(host):
    slug = re.sub(r"[^a-z0-9]+", "-", (host or "").lower()).strip("-")
    if not slug:
        slug = "source"
    if slug[0].isdigit():
        slug = "s-" + slug
    return slug[:60].rstrip("-") or "source"


def _read_json_required(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _merged_settings(raw):
    out = copy.deepcopy(DEFAULT_SETTINGS)
    if raw:
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k].update(v)
            else:
                out[k] = copy.deepcopy(v)
    return out


# ----------------------------------------------------------------------
# frontier config
# ----------------------------------------------------------------------
def load_frontiers(root):
    """Load config/frontiers.json -> (entries, settings).

    Entries are flattened and validated (https-only seeds, public
    hosts, no llms-full.txt). A missing file yields no entries and
    the built-in default settings, so the CLI also works on trees
    that predate the frontier config."""
    root = Path(root)
    path = root / "config" / "frontiers.json"
    if not path.exists():
        return [], _merged_settings(None)
    data = _read_json_required(path)
    if data.get("schema_version") != FRONTIERS_SCHEMA:
        raise ValueError("frontiers.json schema_version != %d"
                         % FRONTIERS_SCHEMA)
    settings = _merged_settings(data.get("settings"))
    batch = settings.get("trial_batch_size")
    if not isinstance(batch, int) or isinstance(batch, bool) or batch < 1:
        raise ValueError("frontiers settings.trial_batch_size must be "
                         "a positive integer (per-run operational "
                         "batch, not a size cap)")
    delay = settings.get("trial_delay_seconds")
    if not isinstance(delay, (int, float)) or isinstance(delay, bool) \
            or float(delay) < 1:
        raise ValueError("frontiers settings.trial_delay_seconds must "
                         "be >= 1 (trial crawls honour >=1 req/s/host)")
    entries = []
    for cat in data.get("categories", []):
        if not isinstance(cat, dict) or not cat.get("id"):
            raise ValueError("frontiers category missing id")
        for e in cat.get("entries", []):
            url = (e.get("url") or "").strip()
            parts = urlsplit(url)
            if parts.scheme.lower() != "https" or not parts.hostname:
                raise ValueError("frontier entry not an https URL: %r" % url)
            if discovery_mod.is_llms_full_url(url):
                raise ValueError("frontier entry must not point at "
                                 "llms-full.txt: %r" % url)
            host = normalize_host(parts.hostname, True)
            if not _is_public_host(host):
                raise ValueError("frontier entry host is not public: %r" % url)
            hint = e.get("license_hint")
            if hint is not None:
                if not isinstance(hint, dict) or not hint.get("id") \
                        or not hint.get("attribution"):
                    raise ValueError("frontier license_hint needs id + "
                                     "attribution: %r" % url)
                hint = {"id": str(hint["id"]),
                        "url": _clean_url(hint.get("url") or "") or None,
                        "attribution": str(hint["attribution"])}
            entries.append({
                "name": str(e.get("name") or host),
                "url": _clean_url(url),
                "host": host,
                "category": str(cat["id"]),
                "path_prefixes": [str(p) for p in e.get("path_prefixes", [])],
                "languages": [str(x) for x in e.get("languages", [])],
                "license_hint": hint,
            })
    entries.sort(key=lambda x: (x["category"], x["url"], x["name"]))
    return entries, settings


# ----------------------------------------------------------------------
# candidate state
# ----------------------------------------------------------------------
def empty_state():
    return {"schema_version": CANDIDATES_SCHEMA, "updated_at": None,
            "candidates": []}


def load_state(root):
    p = Path(root) / "_state" / "candidates.json"
    if not p.exists():
        return empty_state()
    data = _read_json_required(p)
    if data.get("schema_version") != CANDIDATES_SCHEMA \
            or not isinstance(data.get("candidates"), list):
        raise ValueError("candidates.json: bad header")
    return data


def save_state(root, state, now_dt):
    state["schema_version"] = CANDIDATES_SCHEMA
    state["updated_at"] = _now_iso(now_dt)
    state["candidates"] = sorted(state.get("candidates", []),
                                  key=lambda c: c.get("candidate_id", ""))
    text = crawler.write_json(Path(root) / "_state" / "candidates.json", state)
    return text


def _new_card(host, now_iso):
    return {
        "candidate_id": host,
        "host": host,
        "name": host,
        "status": "candidate",
        "score": 0.0,
        "provenance": [],
        "seed_observations": [],
        "inlinks": [],
        "discovered_urls": [],
        "path_prefixes": [],
        "frontiers": [],
        "signals": {
            "robots": {"verdict": "unknown", "fetched_at": None,
                       "http_status": None, "sha256": None},
            "meta_robots": [],
            "x_robots_tag": [],
            "max_snippet": {"declared": None,
                            "effective_cap": SNIPPET_HARD_CAP},
            "tdm_signals": [],
            "login_wall_detected": False,
            "paywall_detected": False,
            "license_links": [],
            "hard_blocks": [],
        },
        "license_status": "unknown",
        "license": {"id": "unknown", "url": None, "attribution": host},
        "auto_discovery": None,
        "trial": None,
        "quarantine": None,
        "promotion": None,
        "source_id": None,
        "reason_codes": [],
        "counts": {"observations": 0, "by_kind": {}},
        "first_seen_at": now_iso,
        "last_seen_at": now_iso,
        "last_checked_at": None,
        "transitions": [],
    }


def _card_by_host(state, host):
    for c in state["candidates"]:
        if c.get("host") == host:
            return c
    return None


def _transition(card, to_status, now_iso, reason):
    frm = card.get("status")
    if frm == to_status:
        return
    card["status"] = to_status
    card.setdefault("transitions", []).append(
        {"from": frm, "to": to_status, "at": now_iso, "reason": reason})


_FILE_SUFFIXES = {"html", "htm", "php", "asp", "aspx", "xml", "txt",
                  "md", "json", "pdf"}


def infer_path_prefixes(urls):
    """Propose path prefixes from curated seed URLs: the seed's
    directory path. A directory-like seed contributes its full path
    (trailing slash ensured); a file-like seed (known file suffix)
    contributes its parent directory. (Live S1 finding: the old
    first-two-segments rule turned https://doc.rust-lang.org/doc/
    stable/book/ into /doc/stable/, widening scope beyond the book,
    and turned file seeds into file-as-prefix junk.)"""
    out = set()
    for u in urls or []:
        path = (urlsplit(u or "").path or "/").rstrip("/")
        if not path.startswith("/"):
            path = "/" + path
        last = path.rsplit("/", 1)[-1]
        suffix = last.rsplit(".", 1)[-1].lower() if "." in last else ""
        if suffix in _FILE_SUFFIXES:
            parent = path.rsplit("/", 1)[0]
            out.add(parent + "/" if parent else "/")
        else:
            out.add(path + "/" if path != "/" else "/")
    return sorted(out)


# ----------------------------------------------------------------------
# broad outbound auto-candidates: seed inference + priority ordering
# (ordering only -- tiers below are never an eligibility gate; every
# discovered public host stays queued and is trialed in batch order)
# ----------------------------------------------------------------------
_DOCS_HOST_LABELS = {"docs", "developer", "dev", "manual", "man",
                     "manpages", "help", "reference", "documentation",
                     "api"}
_DOCS_PATH_SEGMENTS = {"docs", "doc", "documentation", "manual",
                       "man", "reference", "ref", "api", "guide",
                       "guides", "tutorial", "tutorials", "handbook",
                       "book", "spec", "specs"}
# Platform / non-content hosts are *deprioritised* in the trial
# queue (they are usually linked for attribution, embed or social
# reasons, not as primary documentation), never excluded: within
# a large enough batch (or after the higher-priority queue drains)
# they are probed/trialed like everything else and the normal
# robots/signal/quality gates decide.
_DEPRIORITIZE_HOSTS = {
    "github.com", "raw.githubusercontent.com", "google.com",
    "youtube.com", "youtu.be", "x.com", "twitter.com",
    "facebook.com", "instagram.com", "linkedin.com", "reddit.com",
    "tiktok.com", "twitch.tv", "vimeo.com", "pinterest.com",
    "amazon.com", "amazon.co.jp", "amazon.de", "amazon.co.uk",
    "stackoverflow.com", "news.ycombinator.com", "medium.com",
    "wordpress.com", "gstatic.com", "googlesyndication.com",
    "doubleclick.net", "google-analytics.com",
}
_DEPRIORITIZE_SUFFIXES = (".wikipedia.org", ".wikimedia.org",
                          ".blogspot.com", ".slack.com",
                          ".amazonaws.com", ".cloudfront.net")
_DEPRIORITIZE_LABELS = {"login", "signin", "signup", "accounts",
                        "auth", "chat", "addons", "marketplace",
                        "shop", "store"}


def _inlink_stats(card):
    origins = set()
    sources = set()
    https_targets = 0
    targets = []
    for link in card.get("inlinks") or []:
        t = link.get("target_url") or ""
        if t:
            targets.append(t)
            if urlsplit(t).scheme.lower() == "https":
                https_targets += 1
        if link.get("origin_url"):
            origins.add(link["origin_url"])
        if link.get("source_id"):
            sources.add(link["source_id"])
    return {"targets": targets, "distinct_origins": len(origins),
            "distinct_sources": len(sources),
            "https_targets": https_targets}


def _docs_like_reasons(card):
    """(host_docs_like, path_docs_like) ordering bonuses only."""
    host = card.get("host") or ""
    labels = set(host.split("."))
    docs_host = any(lbl in _DOCS_HOST_LABELS
                    or lbl.startswith("docs") for lbl in labels)
    docs_path = False
    for t in _inlink_stats(card)["targets"]:
        segs = [s.lower() for s in urlsplit(t).path.split("/") if s]
        if any(seg in _DOCS_PATH_SEGMENTS or "docs" in seg
               for seg in segs[:2]):
            docs_path = True
            break
    return docs_host, docs_path


def _deprioritized_reason(card):
    """Ordering-only penalty reason for platform/non-content hosts."""
    host = normalize_host(card.get("host") or "", True)
    if host in _DEPRIORITIZE_HOSTS:
        return "platform_host"
    if any(host.endswith(suf) for suf in _DEPRIORITIZE_SUFFIXES):
        return "platform_host"
    labels = set(host.split("."))
    if labels & _DEPRIORITIZE_LABELS:
        return "non_content_label:%s" % sorted(
            labels & _DEPRIORITIZE_LABELS)[0]
    return None


def _priority_components(card):
    """Deterministic queue-ordering components (never a gate)."""
    by_kind = (card.get("counts") or {}).get("by_kind") or {}
    stats = _inlink_stats(card)
    docs_host, docs_path = _docs_like_reasons(card)
    reasons = []
    score = 0.0
    if by_kind.get("frontier_list"):
        score += 0.4
        reasons.append("frontier_seeded")
    if by_kind.get("manual_seed"):
        score += 0.4
        reasons.append("manual_seeded")
    if by_kind.get("seed_list"):
        score += 0.3
        reasons.append("seed_list_seeded")
    if by_kind.get("auto_candidate"):
        score += 0.05
        reasons.append("auto_seeded")
    score += min(0.25, 0.02 * stats["distinct_origins"])
    if stats["distinct_origins"]:
        reasons.append("repeated_inlinks")
    score += min(0.10, 0.03 * stats["distinct_sources"])
    if stats["distinct_sources"] >= 2:
        reasons.append("multi_source_inlinks")
    score += min(0.15, 0.01 * len(stats["targets"]))
    if len(stats["targets"]) >= 3:
        reasons.append("frequent_inlinks")
    if stats["https_targets"]:
        score += 0.05
        reasons.append("https_target")
    if docs_host:
        score += 0.05
        reasons.append("docs_like_host")
    if docs_path:
        score += 0.05
        reasons.append("docs_like_path")
    host = card.get("host") or ""
    if host.endswith((".gov", ".go.jp", ".edu", ".org")) \
            or ".ac." in host:
        score += 0.05
        reasons.append("institutional_host")
    penalty = _deprioritized_reason(card)
    if penalty:
        score -= 0.25
        reasons.append("deprioritized:%s" % penalty)
    return score, reasons, stats


def infer_auto_seed(target_urls):
    """Infer (seed_url, [prefix], stats) for an outbound-only host
    from its observed inbound link targets (link-cluster inference).

    Candidate prefixes are ``/``, the first path segment, the
    parent directory of file-like targets and (depth <= 3) the
    full directory path. A specific prefix wins only when at
    least half of the distinct considered targets (https subset
    when any https target exists, else all targets upgraded to
    https) sit under it and it has support >= 2 -- otherwise the
    grounded scope is ``/``. The seed is a real observed target
    under the chosen prefix (https preferred, then shortest path,
    then lexicographic), never a guessed homepage. Returns
    ``(None, [], {...})`` when no usable http(s) target exists."""
    distinct = []
    seen = set()
    for u in target_urls or []:
        parts = urlsplit(u or "")
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        clean = _clean_url(u)
        if clean and clean not in seen:
            seen.add(clean)
            distinct.append(clean)
    # Prefix support counts every distinct target (http links are
    # still grounded evidence of where the inbound links point);
    # the https preference applies to the chosen seed below.
    considered = distinct
    if not considered:
        return None, [], {"targets_considered": 0, "prefix_support": 0}

    def _prefixes_of(u):
        path = urlsplit(u).path or "/"
        segs = [s for s in path.split("/") if s]
        if any(s in (".", "..") or "%2e" in s.lower() for s in segs):
            return set()
        out = {"/"}
        if segs:
            first = segs[0]
            suffix = (first.rsplit(".", 1)[-1].lower()
                      if "." in first else "")
            if suffix not in _FILE_SUFFIXES:
                out.add("/" + first + "/")
            last = segs[-1]
            last_suffix = (last.rsplit(".", 1)[-1].lower()
                           if "." in last else "")
            if last_suffix in _FILE_SUFFIXES:
                parent = path.rstrip("/").rsplit("/", 1)[0]
                out.add(parent + "/" if parent else "/")
            elif len(segs) <= 3:
                out.add("/" + "/".join(segs) + "/")
        return out

    counts = collections.Counter()
    for u in considered:
        for p in _prefixes_of(u):
            counts[p] += 1
    total = len(considered)
    specific = [p for p, c in counts.items()
                if p != "/" and c >= 2 and c * 2 >= total]
    if specific:
        chosen = sorted(specific,
                        key=lambda p: (-len(p), -counts[p], p))[0]
    else:
        chosen = "/"
    under = [u for u in considered
             if chosen == "/" or (urlsplit(u).path or "/").startswith(chosen)
             or (urlsplit(u).path or "/").rstrip("/") + "/" == chosen]
    if not under:
        under = considered

    def _seed_key(u):
        parts = urlsplit(u)
        upgrade = "https://" + parts.netloc + (parts.path or "/")
        return (0 if parts.scheme.lower() == "https" else 1,
                len([s for s in parts.path.split("/") if s]),
                len(upgrade), upgrade)

    seed = min(under, key=_seed_key)
    parts = urlsplit(seed)
    if parts.scheme.lower() != "https":
        seed = "https://" + parts.netloc + (parts.path or "/")
    return _clean_url(seed), [chosen], {
        "targets_considered": total,
        "prefix_support": int(counts.get(chosen, 0)),
    }


def materialize_auto_seeds(state, now_dt):
    """Give every outbound-only candidate (no manual/frontier/
    seed-list/query-miss seed yet) an inferred seed + prefix from
    its inbound links. Returns the number materialized/updated.
    Frontier/manual/seed-list cards are untouched (their prefixes
    come from curated config), and no host is ever dropped here:
    hosts without usable targets simply stay unseeded until a
    later observation gives them a seed (the trial selector skips
    unseeded outbound-only cards with a reason, never silently)."""
    now_iso = _now_iso(now_dt)
    done = 0
    for card in sorted(state.get("candidates", []),
                       key=lambda c: c.get("host", "")):
        if card.get("status") in ("active", "rejected", "demoted"):
            continue
        kinds = {s.get("kind") for s in card.get("seed_observations", [])}
        if kinds & {"manual_seed", "frontier_list", "seed_list",
                    "query_miss"}:
            continue
        if not card.get("inlinks"):
            continue
        stats = _inlink_stats(card)
        seed, prefixes, inf = infer_auto_seed(stats["targets"])
        if not seed:
            continue
        observe(state, card["host"], now_dt, "auto_candidate",
                seed_url=seed)
        # Replace (not union) any earlier auto inference: the
        # current link cluster is the grounded scope.
        card["_config_prefixes"] = list(prefixes)
        card["auto_discovery"] = {
            "seed_url": seed,
            "inferred_prefixes": list(prefixes),
            "targets_considered": inf["targets_considered"],
            "prefix_support": inf["prefix_support"],
            "distinct_origin_pages": stats["distinct_origins"],
            "distinct_sources": stats["distinct_sources"],
            "https_targets": stats["https_targets"],
            "materialized_at": now_iso,
        }
        done += 1
    return done


def _refresh_card_derived(card):
    kinds = set()
    by_kind = {}
    for s in card.get("seed_observations", []):
        kinds.add(s.get("kind"))
    n_frontier = sum(1 for s in card.get("seed_observations", [])
                     if s.get("kind") == "frontier_list")
    if n_frontier:
        by_kind["frontier_list"] = n_frontier
    n_manual = sum(1 for s in card.get("seed_observations", [])
                   if s.get("kind") == "manual_seed")
    if n_manual:
        by_kind["manual_seed"] = n_manual
    for extra_kind in ("seed_list", "auto_candidate"):
        n_extra = sum(1 for s in card.get("seed_observations", [])
                      if s.get("kind") == extra_kind)
        if n_extra:
            by_kind[extra_kind] = n_extra
    if card.get("inlinks"):
        kinds.add("outbound_link")
        by_kind["outbound_link"] = len(card["inlinks"])
    ev = card.get("discovery_evidence") or {}
    for kind in ("sitemap", "llms_txt", "query_miss"):
        if kind in ev:
            kinds.add(kind)
            by_kind[kind] = int(ev[kind].get("in_scope_count", 0))
    card["provenance"] = sorted(k for k in kinds if k)
    card["counts"] = {"observations": sum(by_kind.values()),
                      "by_kind": by_kind}
    # Example discovered URLs: outbound targets + discovery examples.
    urls = set()
    for link in card.get("inlinks", []):
        if link.get("target_url"):
            urls.add(link["target_url"])
    for kind, rec in (card.get("discovery_evidence") or {}).items():
        urls.update(rec.get("example_urls") or [])
    card["discovered_urls"] = sorted(urls)[:EXAMPLE_URL_LIMIT]
    # Prefixes: curated config/manual prefixes, preserved across
    # repeated refreshes. _config_prefixes is transient (popped
    # below), so a second refresh in the same discover run (after
    # signal probing) must fall back to the already-computed
    # path_prefixes instead of dropping config-only prefixes such
    # as go.dev's /ref/ or sqlite.org's / (live S1 finding).
    # Inference uses curated/operator seed URLs only (manual,
    # frontier, seed-list) -- never discovered / sitemap example
    # URLs, whose alphabetically-first examples (/ , /about/...,
    # /blog/...) widened promoted scope to the whole host in the
    # first live cycle. Outbound-only cards instead carry the
    # link-cluster prefix chosen by materialize_auto_seeds() in
    # _config_prefixes (then preserved via path_prefixes).
    prefixes = set(card.get("_config_prefixes")
                   or card.get("path_prefixes") or [])
    prefixes.update(infer_path_prefixes(
        [s.get("url") for s in card.get("seed_observations", [])
         if s.get("kind") in ("manual_seed", "frontier_list",
                              "seed_list")]))
    card["path_prefixes"] = sorted(prefixes)
    card.pop("_config_prefixes", None)


def _prospect_score(card):
    """Pre-trial queue priority (ordering only, never a gate):
    curated/operator seeds, repeated independent inlinks, https
    targets and discovery evidence raise a card; platform-style
    hosts are deprioritised; trialed/active cards carry their
    trial/active score instead."""
    if card.get("status") == "active":
        return 1.0
    trial = card.get("trial") or {}
    if trial.get("score") is not None:
        return float(trial["score"])
    by_kind = (card.get("counts") or {}).get("by_kind") or {}
    score, _reasons, _stats = _priority_components(card)
    if by_kind.get("sitemap") or by_kind.get("llms_txt"):
        score += 0.2
    if by_kind.get("query_miss"):
        score += 0.1
    if card.get("license_status") == "declared":
        score += 0.05  # preference only, never a gate (policy C)
    return round(max(0.0, min(1.0, score)), 4)


def observe(state, host, now_dt, kind, seed_url=None, origin_url=None,
            target_url=None, source_id=None, category=None, name=None,
            path_prefixes=None, languages=None, license_hint=None):
    """Merge one observation into the candidate for `host`.
    Returns the card, or None when the host is not public."""
    host = normalize_host(host or "", True)
    if not _is_public_host(host):
        return None
    now_iso = _now_iso(now_dt)
    card = _card_by_host(state, host)
    if card is None:
        card = _new_card(host, now_iso)
        state["candidates"].append(card)
    if now_iso > (card.get("last_seen_at") or ""):
        card["last_seen_at"] = now_iso
    if name and (card.get("name") == host or not card.get("name")):
        card["name"] = str(name)
    if path_prefixes:
        cur = set(card.get("_config_prefixes") or [])
        cur.update(str(p) for p in path_prefixes)
        card["_config_prefixes"] = sorted(cur)
    if languages:
        cur = set(card.get("languages") or [])
        cur.update(str(x) for x in languages)
        card["languages"] = sorted(cur)
    if license_hint and card.get("license_status") != "declared":
        card["license_status"] = "declared"
        card["license"] = {"id": license_hint.get("id", "unknown"),
                           "url": license_hint.get("url"),
                           "attribution": license_hint.get("attribution") or host}
    if seed_url:
        obs = {"url": _clean_url(seed_url), "kind": kind,
               "category": category, "source_id": source_id, "name": name}
        if obs not in card["seed_observations"]:
            card["seed_observations"].append(obs)
            card["seed_observations"].sort(
                key=lambda o: (o["url"], o["kind"], o.get("category") or "",
                               o.get("source_id") or ""))
    if kind == "outbound_link" and target_url:
        obs = {"origin_url": _clean_url(origin_url) if origin_url else None,
               "target_url": _clean_url(target_url),
               "source_id": source_id}
        if obs not in card["inlinks"]:
            card["inlinks"].append(obs)
            card["inlinks"].sort(
                key=lambda o: (o.get("origin_url") or "", o["target_url"],
                               o.get("source_id") or ""))
    if category and kind == "frontier_list":
        fr = set(card.get("frontiers") or [])
        fr.add(category)
        card["frontiers"] = sorted(fr)
    return card


# ----------------------------------------------------------------------
# signal probing (robots / meta / TDM / login-wall / sitemap / llms)
# ----------------------------------------------------------------------
def _fetch_checked(url, parser, fetcher, now_dt, max_bytes):
    """Fetch `url` with manual robots-checked redirects (<=5).
    Returns (FetchResult|None, reason|None)."""
    current = url
    visited = {url}
    res = None
    for _hop in range(7):
        if parser is not None and not crawler.robots_can_fetch(
                parser, crawler.UA_TOKEN, current):
            return None, "robots_disallowed"
        res = crawler._fetch(fetcher, current, max_bytes=max_bytes)
        if res.error:
            return None, res.error
        if res.status in crawler.REDIRECT_STATUSES \
                and res.headers.get("location"):
            nxt = urljoin(res.final_url or current, res.headers["location"])
            if normalize_host(urlsplit(nxt).hostname or "", True) \
                    != normalize_host(urlsplit(url).hostname or "", True):
                return None, "redirect_out_of_host"
            if nxt in visited:
                return None, "redirect_loop"
            visited.add(nxt)
            current = nxt
            continue
        return res, None
    return res, "too_many_redirects"


def _decode_body(body, headers):
    m = re.search(br"charset=([\w\-]+)", (body or b"")[:4096], re.I)
    charset = m.group(1).decode("ascii", "ignore") if m else None
    if not charset:
        m = re.search(r"charset=([\w\-]+)", (headers or {}).get(
            "content-type", ""), re.I)
        charset = m.group(1) if m else None
    try:
        return (body or b"").decode(charset or "utf-8", errors="replace")
    except (LookupError, UnicodeDecodeError):
        return (body or b"").decode("utf-8", errors="replace")


def _detect_license_id(url):
    u = (url or "").lower()
    m = re.search(r"creativecommons\.org/licenses/([a-z0-9\-]+)/(\d+\.\d+)", u)
    if m:
        lic = ("CC-" + m.group(1) + "-" + m.group(2)).upper()
        return lic.replace("--", "-")
    for pat, lic in ((r"apache-2\.0", "Apache-2.0"), (r"\bmit\b", "MIT"),
                     (r"gpl-3\.0", "GPL-3.0"), (r"bsd-3-clause", "BSD-3-Clause"),
                     (r"bsd-2-clause", "BSD-2-Clause")):
        if re.search(pat, u):
            return lic
    return "declared-license"


def _probe_seed(card, fetcher, now_dt, settings):
    """Robots + one seed-page probe. Updates card['signals'] and
    license detection in place. Returns the robots info dict."""
    seeds = [s["url"] for s in card.get("seed_observations", [])
             if (s.get("url") or "").startswith("https://")]
    seeds += [u for u in card.get("discovered_urls", [])
              if u.startswith("https://")]
    seed = seeds[0] if seeds else "https://%s/" % card["host"]
    sig = card.setdefault("signals", {})
    info = crawler.fetch_robots(seed, fetcher, now_dt=now_dt)
    sig["robots"] = {
        "verdict": "allowed" if info.get("available") else "unavailable",
        "fetched_at": info.get("fetched_at") or _now_iso(now_dt),
        "http_status": info.get("http_status"),
        "sha256": info.get("sha256"),
    }
    card["last_checked_at"] = _now_iso(now_dt)
    # Evidence is a snapshot of THIS probe: stale blocks from an
    # earlier probe (before a seed/robots change) must not stick.
    hard = set()
    if not info.get("available"):
        hard.add("robots_unavailable")
        sig["hard_blocks"] = sorted(hard)
        return info
    parser = info.get("parser")
    if not crawler.robots_can_fetch(parser, crawler.UA_TOKEN, seed):
        hard.add("robots_disallowed")
        sig["hard_blocks"] = sorted(hard)
        return info
    res, reason = _fetch_checked(seed, parser, fetcher, now_dt,
                                 int(settings.get("trial_max_response_bytes",
                                                  2000000)))
    if res is None:
        hard.add(reason or "network_error")
        sig["hard_blocks"] = sorted(hard)
        return info
    if res.status in (401, 403, 429):
        hard.add("http_%d" % res.status)
        sig["hard_blocks"] = sorted(hard)
        return info
    if res.status != 200:
        hard.add("http_%s" % (res.status or "network_error"))
        sig["hard_blocks"] = sorted(hard)
        return info
    body_sample = (res.body or b"")[:120000].decode("utf-8", "ignore").lower()
    if any(m in body_sample for m in crawler.CAPTCHA_MARKERS) \
            or res.headers.get("cf-mitigated", "").lower() == "challenge":
        hard.add("captcha_challenge")
        sig["hard_blocks"] = sorted(hard)
        return info
    # TDM / AI opt-out headers (best-effort, DESIGN §11.1.2).
    tdm = []
    for name in TDM_HEADER_NAMES:
        if res.headers.get(name):
            tdm.append({"name": name,
                        "value": str(res.headers[name])[:120]})
    if tdm:
        sig["tdm_signals"] = tdm
        hard.add("tdm_optout")
    text = _decode_body(res.body, res.headers)
    ext = extract(text, res.final_url or seed)
    meta_values = list(ext.get("meta_robots") or [])
    xrob = res.headers.get("x-robots-tag", "")
    if xrob:
        sig["x_robots_tag"] = [str(xrob)[:200]]
    sig["meta_robots"] = sorted({str(v)[:200] for v in meta_values})[:10]
    directives = expand_robots_directives(
        parse_robots_directives(meta_values)
        | parse_robots_directives([xrob]))
    for tok in ("noindex", "noarchive", "nosnippet"):
        if tok in directives:
            hard.add(tok)
    declared = parse_max_snippet(meta_values + [xrob])
    sig["max_snippet"] = {
        "declared": declared,
        "effective_cap": SNIPPET_HARD_CAP if declared is None
        else min(SNIPPET_HARD_CAP, declared),
    }
    if declared == 0:
        hard.add("nosnippet")
    whole = (ext.get("whole_text") or "").lower()
    if any(mk in whole for mk in LOGIN_MARKERS):
        sig["login_wall_detected"] = True
        hard.add("login_wall")
    if any(mk in whole for mk in PAYWALL_MARKERS):
        sig["paywall_detected"] = True
        hard.add("paywall")
    # License links (declared = preference only, never a gate).
    links = []
    for href in ext.get("license_hrefs") or []:
        absu = urljoin(res.final_url or seed, href)
        if urlsplit(absu).scheme.lower() in ("http", "https"):
            links.append(_clean_url(absu))
    sig["license_links"] = sorted(set(links))[:10]
    if links and card.get("license_status") != "declared":
        lic_url = sig["license_links"][0]
        card["license_status"] = "declared"
        card["license"] = {
            "id": _detect_license_id(lic_url),
            "url": lic_url,
            "attribution": (card.get("license") or {}).get("attribution")
            or card["host"],
        }
    if ext.get("canonical_href"):
        sig["canonical_url"] = _clean_url(urljoin(
            res.final_url or seed, ext["canonical_href"]))
    sig["final_url"] = _clean_url(res.final_url or seed)
    sig["hard_blocks"] = sorted(hard)
    return info


def _probe_discovery_docs(card, fetcher, now_dt, settings, robots_info):
    """Optional sitemap/llms.txt probe for one candidate (evidence
    snapshot semantics: replaces prior discovery_evidence)."""
    if not (robots_info or {}).get("available"):
        return
    parser = robots_info.get("parser")
    host = card["host"]
    evidence = {}
    # --- sitemap(s): robots entries, else /sitemap.xml probe ---
    sm_urls = list((robots_info.get("rules") or {}).get("sitemaps") or [])
    if not sm_urls:
        sm_urls = ["https://%s/sitemap.xml" % host]
    total = in_scope = 0
    examples = set()
    errors = 0
    fetched = 0
    queue = [u for u in sm_urls
             if normalize_host(urlsplit(u).hostname or "", True) == host][:10]
    seen_sm = set()
    while queue and fetched < 10:
        sm = queue.pop(0)
        if sm in seen_sm or discovery_mod.is_llms_full_url(sm):
            continue
        seen_sm.add(sm)
        res, reason = _fetch_checked(sm, parser, fetcher, now_dt, 5000000)
        if res is None or res.status != 200:
            errors += 1
            continue
        fetched += 1
        parsed = discovery_mod.parse_sitemap(res.body)
        if parsed.get("error"):
            errors += 1
            continue
        total += int(parsed.get("total") or 0)
        if parsed.get("kind") == "index":
            for e in parsed.get("entries", [])[:10]:
                loc = e.get("loc") or ""
                if normalize_host(urlsplit(loc).hostname or "", True) == host:
                    queue.append(loc)
            continue
        for e in parsed.get("entries", []):
            loc = e.get("loc") or ""
            if normalize_host(urlsplit(loc).hostname or "", True) == host:
                in_scope += 1
                examples.add(_clean_url(loc))
    evidence["sitemap"] = {
        "fetched_at": _now_iso(now_dt), "fetches": fetched,
        "entry_count": total, "in_scope_count": in_scope,
        "errors": errors,
        "example_urls": sorted(examples)[:EXAMPLE_URL_LIMIT],
    }
    # --- llms.txt (links only; llms-full.txt never fetched) ---
    llms_url = "https://%s/llms.txt" % host
    res, reason = _fetch_checked(llms_url, parser, fetcher, now_dt, 500000)
    if res is not None and res.status == 200:
        text = _decode_body(res.body, res.headers)
        links, full_skipped, _trunc = discovery_mod.parse_llms_links(
            text, res.final_url or llms_url, max_links=500)
        same = [u for u in links
                if normalize_host(urlsplit(u).hostname or "", True) == host]
        evidence["llms_txt"] = {
            "fetched_at": _now_iso(now_dt), "fetches": 1,
            "entry_count": len(links), "in_scope_count": len(same),
            "llms_full_skipped": full_skipped, "errors": 0,
            "example_urls": sorted({_clean_url(u) for u in same})[:EXAMPLE_URL_LIMIT],
        }
    card["discovery_evidence"] = evidence


# ----------------------------------------------------------------------
# discover
# ----------------------------------------------------------------------
def _outbound_observations(root, artifacts_dir=None):
    """Yield (source_id, origin_url|None, target_url) from every
    persisted evidence source, in deterministic order."""
    root = Path(root)
    # (a) conditional-GET stored links (in-scope for their source,
    # so these mostly re-observe active hosts deterministically).
    cond_path = root / "_state" / "conditional.json"
    if cond_path.exists():
        try:
            cond = _read_json_required(cond_path)
        except Exception:
            cond = {}
        for sid in sorted((cond.get("sources") or {})):
            entries = cond["sources"][sid] or {}
            seen_pairs = set()
            for key in sorted(entries):
                e = entries[key] or {}
                origin = e.get("final_url") or key
                for link in sorted(e.get("links") or []):
                    if (origin, link) in seen_pairs:
                        continue
                    seen_pairs.add((origin, link))
                    yield (sid, origin, link)
    # (b) manifest allowlist_out audit items (bounded by the
    # existing 100-per-reason manifest cap; origin unknown).
    allowlist_path = root / "config" / "allowlist.json"
    sids = []
    if allowlist_path.exists():
        try:
            sids = sorted(c["id"] for c in
                          _read_json_required(allowlist_path).get("sources", []))
        except Exception:
            sids = []
    for sid in sids:
        mpath = root / "sources" / sid / "manifest.json"
        if not mpath.exists():
            continue
        try:
            man = _read_json_required(mpath)
        except Exception:
            continue
        for v in man.get("versions", []):
            for item in v.get("skipped_items", []):
                if item.get("reason") == "allowlist_out" and item.get("url"):
                    yield (sid, None, item["url"])
    # (c) per-run external_outlinks: local crawl summary, then
    # workflow artifacts (result.json files, path-sorted).
    summaries = []
    local = root / "results" / "crawl-latest.json"
    if local.exists():
        summaries.append(local)
    if artifacts_dir:
        adir = Path(artifacts_dir)
        if adir.is_dir():
            summaries.extend(sorted(adir.rglob("result.json")))
    for spath in summaries:
        try:
            data = _read_json_required(spath)
        except Exception:
            continue
        for sid in sorted((data.get("sources") or {})):
            for obs in (data["sources"][sid].get("external_outlinks") or []):
                if obs.get("target_url"):
                    yield (sid, obs.get("origin_url"), obs["target_url"])


def _query_miss_urls(path):
    """URLs from an optional query-misses file. Query text is
    deliberately never returned (privacy boundary, DESIGN R5):
    only explicit URL fields are read."""
    data = _read_json_required(path)
    urls = []
    items = data.get("misses", data) if isinstance(data, dict) else data
    if isinstance(items, dict):
        items = items.get("urls", [])
    for it in items or []:
        if isinstance(it, str):
            urls.append(it)
        elif isinstance(it, dict):
            for key in ("url", "candidate_urls", "urls"):
                v = it.get(key)
                if isinstance(v, str):
                    urls.append(v)
                elif isinstance(v, list):
                    urls.extend(str(x) for x in v)
    return [u for u in urls if urlsplit(u).scheme.lower() in ("http", "https")]


def _seed_list_urls(path):
    """URLs from an operator seed list (extensible frontier source):
    a text file with one URL or bare domain per line (``#``
    comments allowed, bare domains get ``https://``), or a JSON
    list / ``{"urls": [...]}`` / ``{"seeds": [...]}`` value.
    Normalised to https; private/loopback hosts are refused by
    ``observe`` downstream. This is the $0 extensible seam for
    public lists (e.g. a Tranco extract dropped in by an operator)
    -- prospecting itself never fetches a third-party list."""
    p = Path(path)
    if p.suffix.lower() == ".json":
        data = _read_json_required(p)
        items = data
        if isinstance(data, dict):
            items = data.get("urls") or data.get("seeds") or []
        out = []
        for it in items or []:
            if isinstance(it, str):
                out.append(it)
            elif isinstance(it, dict) and isinstance(it.get("url"), str):
                out.append(it["url"])
            elif isinstance(it, dict) and isinstance(it.get("host"), str):
                out.append("https://" + it["host"].strip("/"))
        raw = out
    else:
        raw = []
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                raw.append(s.split()[0])
    out = []
    for u in raw:
        u = (u or "").strip().strip(",")
        if not u:
            continue
        if "://" not in u:
            u = "https://" + u
        parts = urlsplit(u)
        if parts.scheme.lower() == "http":
            u = "https://" + u.split("://", 1)[1]
        if urlsplit(u).scheme.lower() == "https" and urlsplit(u).hostname:
            out.append(u)
    return out


def discover(root, now_dt=None, *, include_frontier=True,
             include_outbound=True, query_misses_path=None,
             seed_list_path=None, materialize_auto_seeds_flag=True,
             artifacts_dir=None, fetcher=None, settings=None,
             fetch_signals=False, fetch_discovery_docs=False,
             host_filter=None, limit=None):
    """Prospecting pass. Returns (state, summary). Does not write
    files itself except through the caller's save_state; with a
    fetcher + fetch_signals it performs robots/seed probes."""
    root = Path(root)
    now_dt = now_dt or crawler.now_utc()
    now_iso = _now_iso(now_dt)
    if settings is None:
        _entries, settings = load_frontiers(root)
    else:
        _entries = []
    state = load_state(root)
    allowlist = crawler.load_allowlist(root)
    removals = crawler.load_removals(root)
    counts = {"frontier": 0, "outbound": 0, "query_miss": 0,
              "seed_list": 0, "auto_seeds": 0,
              "active_backfill": 0, "signals_fetched": 0}

    # (a) backfill active manual sources (deduped by host).
    for cfg in sorted(allowlist.get("sources", []), key=lambda c: c["id"]):
        for h in cfg.get("hosts", []):
            card = observe(state, h, now_dt, "manual_seed",
                           source_id=cfg["id"], name=cfg.get("name"),
                           path_prefixes=cfg.get("path_prefixes") or [],
                           languages=cfg.get("languages") or [])
            if card is None:
                continue
            counts["active_backfill"] += 1
            for seed in cfg.get("seeds", []):
                observe(state, h, now_dt, "manual_seed", seed_url=seed,
                        source_id=cfg["id"], name=cfg.get("name"))
            card["status"] = "active"
            card["source_id"] = cfg["id"]
            lic = cfg.get("license") or {}
            card["license_status"] = "declared"
            card["license"] = {"id": lic.get("id", "unknown"),
                               "url": lic.get("url"),
                               "attribution": lic.get("attribution") or h}
            if cfg.get("name"):
                card["name"] = cfg["name"]

    # (b) curated frontier.
    if include_frontier:
        entries, _disk_settings = load_frontiers(root)
        for e in entries:
            observe(state, e["host"], now_dt, "frontier_list",
                    seed_url=e["url"], category=e["category"],
                    name=e["name"], path_prefixes=e["path_prefixes"],
                    languages=e["languages"],
                    license_hint=e.get("license_hint"))
            counts["frontier"] += 1

    # (c) outbound links from persisted crawl evidence. Self-links
    # (origin host == target host, e.g. stored conditional links
    # of an active source pointing at itself) are not candidate
    # evidence and are skipped -- they would otherwise bloat
    # active cards with thousands of in-scope self references.
    if include_outbound:
        for sid, origin, target in _outbound_observations(root, artifacts_dir):
            thost = host_of(target, True)
            if not thost:
                continue
            if origin and host_of(origin, True) == thost:
                continue
            observe(state, thost, now_dt, "outbound_link",
                    origin_url=origin, target_url=target, source_id=sid)
            counts["outbound"] += 1

    # (d) optional query-miss URLs (host/counts only, never query text).
    if query_misses_path:
        ev_by_host = collections.Counter()
        for u in _query_miss_urls(query_misses_path):
            h = host_of(u, True)
            if h:
                ev_by_host[h] += 1
                observe(state, h, now_dt, "query_miss", seed_url=u)
        for card in state["candidates"]:
            if card["host"] in ev_by_host:
                ev = card.setdefault("discovery_evidence", {})
                prev = int((ev.get("query_miss") or {}).get("in_scope_count", 0))
                ev["query_miss"] = {
                    "fetched_at": now_iso,
                    "in_scope_count": prev + ev_by_host[card["host"]],
                    "example_urls": [],
                }
                counts["query_miss"] += ev_by_host[card["host"]]

    # (d2) optional operator seed list (extensible frontier source:
    # one URL/domain per line or JSON; normalised to https).
    if seed_list_path:
        for u in _seed_list_urls(seed_list_path):
            h = host_of(u, True)
            if h:
                observe(state, h, now_dt, "seed_list", seed_url=u)
                counts["seed_list"] += 1

    # (d3) self-feeding materialisation: outbound-only hosts gain
    # an inferred seed + prefix from their inbound links. Nothing
    # is dropped here -- every public host discovered above stays
    # in the persisted candidate pool with provenance.
    if materialize_auto_seeds_flag:
        counts["auto_seeds"] = materialize_auto_seeds(state, now_dt)

    # (e) removals are a permanent guard for non-active candidates.
    for card in state["candidates"]:
        if card.get("status") == "active":
            continue
        probe_url = "https://%s/" % card["host"]
        seeds = [s["url"] for s in card.get("seed_observations", [])]
        if any(crawler.matches_removals(page_key(u), removals)
               for u in seeds + [probe_url]):
            if card.get("status") != "rejected":
                _transition(card, "rejected", now_iso, "removed_by_removals")
            card["reason_codes"] = ["removed_by_removals"]

    for card in state["candidates"]:
        _refresh_card_derived(card)
        if card.get("status") not in ("trial",):
            card["score"] = _prospect_score(card)

    # (f) optional live signal probes.
    if fetch_signals:
        if fetcher is None:
            fetcher = _default_fetcher(settings)
        targets = [c for c in state["candidates"]
                   if c.get("status") in ("candidate", "trial", "quarantined")]
        if host_filter:
            targets = [c for c in targets
                       if c["host"] == normalize_host(host_filter, True)]
        targets.sort(key=lambda c: (-(c.get("score") or 0), c["host"]))
        if limit is not None:
            targets = targets[:int(limit)]
        for card in targets:
            info = _probe_seed(card, fetcher, now_dt, settings)
            counts["signals_fetched"] += 1
            if fetch_discovery_docs:
                _probe_discovery_docs(card, fetcher, now_dt, settings, info)
            hard = (card.get("signals") or {}).get("hard_blocks") or []
            if hard and card.get("status") != "active":
                card.setdefault("signals", {})["hard_blocks"] = sorted(set(hard))
                _transition(card, "quarantined", now_iso, sorted(set(hard))[0])
                card["quarantine"] = {
                    "reason": sorted(set(hard))[0],
                    "since": now_iso,
                    "until": _now_iso(now_dt + timedelta(
                        days=int(settings.get("quarantine_days", 30)))),
                }
                card["reason_codes"] = sorted(set(hard))
            _refresh_card_derived(card)
            if card.get("status") not in ("trial", "active"):
                card["score"] = _prospect_score(card)

    state["candidates"].sort(key=lambda c: c.get("candidate_id", ""))
    summary = {
        "candidates": len(state["candidates"]),
        "active": sum(1 for c in state["candidates"] if c.get("status") == "active"),
        "candidate": sum(1 for c in state["candidates"] if c.get("status") == "candidate"),
        "quarantined": sum(1 for c in state["candidates"] if c.get("status") == "quarantined"),
        "rejected": sum(1 for c in state["candidates"] if c.get("status") == "rejected"),
        "observations": counts,
        "hosts": sorted(c["host"] for c in state["candidates"]),
    }
    return state, summary


def _default_fetcher(settings):
    s = settings or DEFAULT_SETTINGS
    base = crawler.RealFetcher(
        timeout=int(s.get("trial_timeout_seconds", 18)),
        max_bytes=int(s.get("trial_max_response_bytes", 2000000)))
    return crawler.RateLimitedFetcher(
        base, default_delay=float(s.get("trial_delay_seconds", 1.0)))


def _load_hosts_state(root):
    """Best-effort _state/hosts.json health map for the trial
    selector (cooldown/pause honouring); {} when absent/broken --
    selector then simply has no cooldown evidence to skip on."""
    p = Path(root) / "_state" / "hosts.json"
    if not p.exists():
        return {}
    try:
        data = _read_json_required(p)
    except Exception:
        return {}
    return data.get("hosts") or {}


def select_trial_batch(state, now_dt=None, batch_size=None,
                       hosts_state=None, settings=None):
    """Pick the next per-run trial batch from the persisted queue.

    Eligibility (never by category/size): status must not be
    active/rejected/demoted, a quarantined card is eligible again
    only after ``quarantine.until`` (retry after expiry), a
    qualifying unexpired trial is skipped (it awaits promotion),
    an expired trial is eligible for re-trial, hosts paused or
    in cooldown in ``hosts_state`` are skipped (cooldowns are
    honoured, never forced), and outbound-only cards need a seed
    (curated/operator/auto/query) -- unseeded cards are reported
    skipped with ``no_seed`` until a later discover materialises
    one. Eligible hosts are ordered by queue priority
    (``_prospect_score`` + a capped age bonus, so long-queued
    hosts steadily rise) then host name; the first ``batch_size``
    (default ``settings.trial_batch_size``) are selected, the rest
    are reported ``deferred`` for later runs -- nothing is dropped.
    Returns {selected, selected_details, deferred, skipped}."""
    now_dt = now_dt or crawler.now_utc()
    if batch_size is None:
        batch_size = int((settings or DEFAULT_SETTINGS).get(
            "trial_batch_size", 5))
    batch_size = int(batch_size)
    if batch_size < 1:
        raise ValueError("trial batch size must be >= 1 (per-run "
                         "operational bound, not a corpus cap)")
    paused, cooldown = set(), set()
    for h, entry in (hosts_state or {}).items():
        health = (entry or {}).get("health") or {}
        nh = normalize_host(h, True)
        if health.get("paused"):
            paused.add(nh)
        cd = crawler._parse_iso_z(health.get("cooldown_until"))
        if cd is not None and now_dt < cd:
            cooldown.add(nh)
    eligible, skipped = [], []
    for card in state.get("candidates", []):
        host = card.get("host") or ""
        status = card.get("status")
        reasons = []
        trial = card.get("trial") or {}
        trial_exp = crawler._parse_iso_z(trial.get("expires_at"))
        trial_expired = trial_exp is not None and now_dt >= trial_exp
        if status == "active":
            reasons.append("already_active")
        elif status == "rejected":
            reasons.append("rejected_removals")
        elif status == "demoted":
            reasons.append("demoted")
        elif status == "quarantined":
            until = crawler._parse_iso_z(
                (card.get("quarantine") or {}).get("until"))
            if until is not None and now_dt < until:
                reasons.append("quarantined:%s" % (
                    (card.get("quarantine") or {}).get("reason")
                    or (card.get("reason_codes") or ["?"])[0]))
        if status == "trial" and trial.get("decision") == "qualify" \
                and not trial_expired:
            reasons.append("already_trialed_qualifying")
        seeded_kinds = {s.get("kind") for s in
                        card.get("seed_observations", [])}
        if not (seeded_kinds & {"manual_seed", "frontier_list",
                                "seed_list", "auto_candidate",
                                "query_miss"}):
            # Legacy fallback: a card with only discovered example
            # URLs can still be seeded by its oldest observation;
            # cards with neither stay queued (reported, not dropped).
            if not any((u or "").startswith("https://")
                       for u in card.get("discovered_urls") or []):
                reasons.append("no_seed")
        nh = normalize_host(host, True)
        if nh in paused:
            reasons.append("host_paused")
        elif nh in cooldown:
            reasons.append("host_cooldown")
        if reasons:
            skipped.append({"host": host,
                            "reasons": sorted(set(reasons))})
            continue
        priority = _prospect_score(card)
        first = crawler._parse_iso_z(card.get("first_seen_at"))
        if first is not None and now_dt > first:
            weeks = (now_dt - first).days // 7
            priority = round(min(1.0, priority
                                 + min(0.2, 0.02 * weeks)), 4)
        eligible.append({"host": host, "priority": priority,
                         "status": status})
    eligible.sort(key=lambda e: (-e["priority"], e["host"]))
    selected = eligible[:batch_size]
    deferred = eligible[batch_size:]
    return {
        "selected": [e["host"] for e in selected],
        "selected_details": selected,
        "deferred": [e["host"] for e in deferred],
        "skipped": sorted(skipped, key=lambda s: s["host"]),
        "batch_size": batch_size,
    }


# ----------------------------------------------------------------------
# trial crawl + quality
# ----------------------------------------------------------------------
def simhash64(text):
    """64-bit SimHash over character 5-gram shingles of the
    normalized text (works for spaced and CJK text alike)."""
    t = collapse_ws(unicodedata.normalize("NFKC", text or "").lower())
    if not t:
        return 0
    grams = [t[i:i + 5] for i in range(len(t) - 4)] if len(t) >= 5 else [t]
    weights = collections.Counter(grams)
    # Hash each distinct shingle once (live S1 finding: hashing inside
    # the 64-bit loop cost ~73 s CPU just to fingerprint the current
    # 931-page index). Semantics are unchanged: same hashes, same sums.
    hashed = [(int.from_bytes(
        hashlib.sha256(gram.encode("utf-8")).digest()[:8], "big"), w)
        for gram, w in weights.items()]
    fingerprint = 0
    for bit in range(64):
        s = 0
        for h, w in hashed:
            s += w if (h >> bit) & 1 else -w
        if s > 0:
            fingerprint |= (1 << bit)
    return fingerprint


def _hamming(a, b):
    return bin(int(a) ^ int(b)).count("1")


def load_index_fingerprints(root):
    try:
        records = crawler.load_catalog_records(Path(root))
    except Exception:
        records = []
    page_hashes = set()
    simhashes = set()
    by_page = collections.defaultdict(list)
    for r in records:
        by_page[r.get("canonical_url")].append(r)
        if r.get("page_hash"):
            page_hashes.add(r["page_hash"])
    for recs in by_page.values():
        text = " ".join(
            (r.get("title") or "") + " " + " ".join(r.get("heading_path") or [])
            + " " + (r.get("heading") or "") + " " + (r.get("snippet") or "")
            for r in recs)
        if text.strip():
            simhashes.add(simhash64(text))
    return {"page_hashes": page_hashes, "simhashes": simhashes,
            "pages": len(by_page), "records": len(records)}


def compute_trial_quality(records, result, fingerprints, settings):
    mosaic = settings.get("mosaic") or {}
    budget_chars = int(mosaic.get("page_snippet_budget_chars",
                                   MOSAIC_DEFAULT_CHARS))
    budget_sections = int(mosaic.get("max_sections_per_page",
                                     MOSAIC_DEFAULT_SECTIONS))
    by_page = collections.OrderedDict()
    for r in records:
        by_page.setdefault(r.get("canonical_url"), []).append(r)
    extractable = len(by_page)
    sections = len(records)
    snippet_ratio = (sum(1 for r in records if (r.get("snippet") or "").strip())
                     / sections) if sections else 0.0
    heading_pages = 0
    for recs in by_page.values():
        if any(len(r.get("heading_path") or []) > 1
               or (r.get("heading") or "") != (r.get("title") or "")
               for r in recs):
            heading_pages += 1
    heading_ratio = (heading_pages / extractable) if extractable else 0.0
    # Mosaic impact: sections that would be dropped under the
    # per-page budget in document (record) order.
    dropped = 0
    overrun_pages = 0
    for recs in by_page.values():
        total = 0
        page_dropped = 0
        for i, r in enumerate(recs):
            total += int(r.get("snippet_chars") or len(r.get("snippet") or ""))
            if i >= budget_sections or total > budget_chars:
                page_dropped += 1
        dropped += page_dropped
        if page_dropped:
            overrun_pages += 1
    mosaic_drop_ratio = (dropped / sections) if sections else 0.0
    # Near-duplicates vs the published index.
    near_dup = 0
    page_hashes = fingerprints.get("page_hashes") or set()
    simhashes = fingerprints.get("simhashes") or set()
    for recs in by_page.values():
        if any(r.get("page_hash") in page_hashes for r in recs):
            near_dup += 1
            continue
        text = " ".join(
            (r.get("title") or "") + " " + " ".join(r.get("heading_path") or [])
            + " " + (r.get("heading") or "") + " " + (r.get("snippet") or "")
            for r in recs)
        if not text.strip():
            continue
        sh = simhash64(text)
        if any(_hamming(sh, other) <= 3 for other in simhashes):
            near_dup += 1
    near_dup_ratio = (near_dup / extractable) if extractable else 0.0
    langs = collections.Counter(r.get("lang") for r in records if r.get("lang"))
    fetched = int((result.get("counts") or {}).get("fetched", 0))
    extract_ratio = (extractable / fetched) if fetched else 0.0
    score = (0.35 * extract_ratio + 0.25 * snippet_ratio
             + 0.15 * heading_ratio + 0.15 * (1.0 - near_dup_ratio)
             + 0.10 * (1.0 - mosaic_drop_ratio))
    if fetched == 0:
        score = 0.0
    return {
        "extractable_pages": extractable,
        "extractable_ratio": round(extract_ratio, 4),
        "sections": sections,
        "snippet_ratio": round(snippet_ratio, 4),
        "heading_ratio": round(heading_ratio, 4),
        "near_duplicate_pages": near_dup,
        "near_duplicate_ratio": round(near_dup_ratio, 4),
        "mosaic_dropped_sections": dropped,
        "mosaic_overrun_pages": overrun_pages,
        "mosaic_drop_ratio": round(mosaic_drop_ratio, 4),
        "languages": sorted(langs),
        "score": round(max(0.0, min(1.0, score)), 4),
    }


def _quality_failures(quality, settings):
    p = settings.get("promotion") or {}
    reasons = []
    fetched_ok = quality["extractable_pages"] >= int(p.get("min_extractable_pages", 3))
    if not fetched_ok:
        reasons.append("low_extractable_pages")
    if quality["extractable_ratio"] < float(p.get("min_extractable_ratio", 0.5)):
        reasons.append("low_extractable_ratio")
    if quality["snippet_ratio"] < float(p.get("min_snippet_ratio", 0.5)):
        reasons.append("low_snippet_ratio")
    if quality["heading_ratio"] < float(p.get("min_heading_ratio", 0.3)):
        reasons.append("low_heading_ratio")
    if quality["near_duplicate_ratio"] > float(p.get("max_near_duplicate_ratio", 0.5)):
        reasons.append("near_duplicate")
    if quality["mosaic_drop_ratio"] > float(p.get("max_mosaic_drop_ratio", 0.5)):
        reasons.append("mosaic_overrun")
    if quality["score"] < float(p.get("min_score", 0.5)):
        reasons.append("low_score")
    return reasons


def run_trial(root, state, host, fetcher=None, now_dt=None,
              max_pages=None, settings=None, fingerprints=None):
    """Capped trial crawl of one candidate. Records stay in
    memory only; the card gains aggregate quality numbers."""
    root = Path(root)
    now_dt = now_dt or crawler.now_utc()
    now_iso = _now_iso(now_dt)
    if settings is None:
        _e, settings = load_frontiers(root)
    host = normalize_host(host, True)
    card = _card_by_host(state, host)
    if card is None:
        raise ValueError("unknown candidate host: %s" % host)
    if card.get("status") == "active":
        raise ValueError("candidate %s is already active" % host)
    if card.get("status") == "rejected":
        raise ValueError("candidate %s is rejected (removals guard)" % host)
    cap = int(max_pages if max_pages is not None
              else settings.get("trial_max_pages", 20))
    if cap < 1 or cap > TRIAL_HARD_MAX_PAGES:
        raise ValueError("trial --max-pages must be within 1..%d (single-"
                         "trial safety bound, not an index size cap)"
                         % TRIAL_HARD_MAX_PAGES)
    allowlist = crawler.load_allowlist(root)
    removals = crawler.load_removals(root)
    if fetcher is None:
        fetcher = _default_fetcher(settings)
    elif not isinstance(fetcher, crawler.RateLimitedFetcher):
        fetcher = crawler.RateLimitedFetcher(
            fetcher,
            default_delay=float(settings.get("trial_delay_seconds", 1.0)))

    # Signal probe first (robots fail-closed; also warms the
    # robots cache handed to crawl_source below).
    robots_info = _probe_seed(card, fetcher, now_dt, settings)
    card["score"] = _prospect_score(card)
    hard = set((card.get("signals") or {}).get("hard_blocks") or [])
    trial = {
        "started_at": now_iso,
        "expires_at": _now_iso(now_dt + timedelta(
            days=int(settings.get("trial_days", 14)))),
        "pages_cap": cap,
        "pages_fetched": 0,
        "extractable_pages": 0,
        "sections": 0,
        "skipped": {},
        "failed": {},
        "quality": None,
        "score": 0.0,
        "decision": None,
        "decided_at": None,
        "reason_codes": [],
    }
    card["trial"] = trial
    _transition(card, "trial", now_iso, "trial_started")

    def _quarantine(reason_codes):
        trial["decision"] = "quarantine"
        trial["decided_at"] = now_iso
        trial["reason_codes"] = sorted(set(reason_codes))
        card["reason_codes"] = sorted(set(reason_codes))
        _transition(card, "quarantined", now_iso, sorted(set(reason_codes))[0])
        card["quarantine"] = {
            "reason": sorted(set(reason_codes))[0],
            "since": now_iso,
            "until": _now_iso(now_dt + timedelta(
                days=int(settings.get("quarantine_days", 30)))),
        }
        card["score"] = _prospect_score(card)

    seeds = sorted({s["url"] for s in card.get("seed_observations", [])
                    if (s.get("url") or "").startswith("https://")})
    if not seeds:
        seeds = sorted(u for u in card.get("discovered_urls", [])
                       if u.startswith("https://"))[:5]
    if hard:
        _quarantine(sorted(hard))
        return card
    if not seeds:
        _quarantine(["no_https_seed"])
        return card
    if any(crawler.matches_removals(page_key(u), removals) for u in seeds):
        _transition(card, "rejected", now_iso, "removed_by_removals")
        card["reason_codes"] = ["removed_by_removals"]
        trial["decision"] = "rejected"
        trial["decided_at"] = now_iso
        trial["reason_codes"] = ["removed_by_removals"]
        return card

    lic = card.get("license") or {}
    trial_cfg = {
        "id": slugify_source_id(host),
        "name": card.get("name") or host,
        "hosts": [host],
        "languages": card.get("languages") or [],
        "license": {"id": lic.get("id") or "unknown",
                    "url": lic.get("url"),
                    "attribution": lic.get("attribution") or host},
        "max_pages": cap,
        "max_response_bytes": int(settings.get("trial_max_response_bytes",
                                               2000000)),
        "path_prefixes": ["/"],
        "profile": {
            "budget": {"max_pages": cap},
            "discovery": {"sitemap": "off", "llms_txt": "off",
                          "follow_links": True, "max_depth": 2},
        },
        "rate_limit": {"delay_seconds": float(settings.get(
            "trial_delay_seconds", 1.0)),
            "requests_per_second": 1, "timeout_seconds": int(settings.get(
                "trial_timeout_seconds", 18)), "max_redirects": 5},
        "seeds": seeds[:10],
        "status": "active",
        "strip_www": True,
        "trailing_slash": "strip",
        "version": "current",
    }
    hosts_state = None
    if robots_info and robots_info.get("available"):
        cached = {k: robots_info.get(k) for k in (
            "fetched_at", "http_status", "sha256", "policy",
            "ttl_seconds", "expires_at", "rules")}
        hosts_state = {"hosts": {host: {"robots": cached}}}
    result = crawler.crawl_source(
        trial_cfg, fetcher, removals=removals,
        now_fn=crawler._source_run_clock(now_dt),
        limit_pages=cap, hosts_state=hosts_state,
        conditional_state={}, allowlist=allowlist)
    records = result.get("records") or []
    trial["pages_fetched"] = int((result.get("counts") or {}).get("fetched", 0))
    trial["skipped"] = dict(sorted((result.get("skipped_counter") or {}).items()))
    trial["failed"] = dict(sorted((result.get("failed_counter") or {}).items()))
    if fingerprints is None:
        fingerprints = load_index_fingerprints(root)
    quality = compute_trial_quality(records, result, fingerprints, settings)
    trial["quality"] = quality
    trial["extractable_pages"] = quality["extractable_pages"]
    trial["sections"] = quality["sections"]
    trial["score"] = quality["score"]
    # Ephemeral: trial records are dropped here and never written.
    del records, result

    hard_reasons = set(hard)
    skipped = trial["skipped"]
    failed = trial["failed"]
    if trial["pages_fetched"] == 0:
        for reason in ("robots_disallowed", "robots_unavailable",
                       "noindex", "noarchive", "nosnippet"):
            if skipped.get(reason):
                hard_reasons.add(reason)
    for reason in ("http_401", "http_403", "http_429", "captcha_challenge"):
        if failed.get(reason):
            hard_reasons.add(reason)
    if hard_reasons:
        _quarantine(sorted(hard_reasons))
        return card
    failures = _quality_failures(quality, settings)
    if failures:
        _quarantine(failures)
        return card
    trial["decision"] = "qualify"
    trial["decided_at"] = now_iso
    trial["reason_codes"] = []
    card["reason_codes"] = []
    card["quarantine"] = None
    card["score"] = quality["score"]
    return card


# ----------------------------------------------------------------------
# promotion / expiry / demotion
# ----------------------------------------------------------------------
def evaluate_promotion(card, settings, removals, active_hosts,
                       active_ids, now_dt):
    """Pure promotion gate. Returns (qualify, sorted reason codes).
    Size/counts are never consulted (no size caps)."""
    reasons = []
    if card.get("status") == "active":
        return False, ["already_active"]
    if card.get("status") != "trial":
        reasons.append("not_trialed")
    trial = card.get("trial") or {}
    if trial.get("decision") != "qualify":
        reasons.append("trial_not_qualifying")
    expires = trial.get("expires_at")
    if expires and now_dt >= (crawler._parse_iso_z(expires) or now_dt):
        reasons.append("trial_expired")
    sig = card.get("signals") or {}
    hard = sig.get("hard_blocks") or []
    if hard:
        reasons.extend(hard)
    robots = sig.get("robots") or {}
    if robots.get("verdict") != "allowed":
        reasons.append("robots_not_allowed")
    seeds = [s.get("url") for s in card.get("seed_observations", [])]
    probe_url = "https://%s/" % card.get("host", "")
    if any(crawler.matches_removals(page_key(u), removals)
           for u in seeds + [probe_url] if u):
        reasons.append("removed_by_removals")
    if normalize_host(card.get("host") or "", True) in active_hosts:
        reasons.append("host_already_active")
    quality = trial.get("quality")
    if quality:
        reasons.extend(_quality_failures(quality, settings))
    lic = card.get("license") or {}
    if not (lic.get("attribution") or "").strip():
        reasons.append("missing_attribution")
    return (not reasons), sorted(set(reasons))


def _promoted_cfg(card, settings, taken_ids):
    host = card["host"]
    sid = slugify_source_id(host)
    base, n = sid, 2
    while sid in taken_ids:
        sid = "%s-%d" % (base, n)
        n += 1
    seeds = sorted({s["url"] for s in card.get("seed_observations", [])
                    if (s.get("url") or "").startswith("https://")})
    if not seeds:
        seeds = sorted(u for u in card.get("discovered_urls", [])
                       if u.startswith("https://"))
    seeds = seeds[:SEED_LIMIT_ON_PROMOTE]
    lic = dict(card.get("license") or {})
    if not lic.get("url"):
        lic["url"] = seeds[0] if seeds else "https://%s/" % host
    lic.setdefault("id", "unknown")
    lic.setdefault("attribution", host)
    quality = (card.get("trial") or {}).get("quality") or {}
    languages = quality.get("languages") or card.get("languages") or []
    return {
        "hosts": [host],
        "id": sid,
        "languages": list(languages),
        "license": lic,
        "max_pages": 70,
        "max_response_bytes": 2000000,
        "name": card.get("name") or host,
        "path_prefixes": card.get("path_prefixes") or ["/"],
        "profile": {
            "budget": {"max_pages": 70},
            "discovery": {"llms_txt": "links", "max_depth": 3,
                          "sitemap": "auto"},
        },
        "rate_limit": {"delay_seconds": 1.0, "max_redirects": 5,
                       "requests_per_second": 1, "timeout_seconds": 18},
        "seeds": seeds,
        "status": "active",
        "strip_www": True,
        "trailing_slash": "strip",
        "version": "current",
    }


def promote(root, state, now_dt=None, settings=None, apply=False):
    """Dry-run by default; --apply (apply=True) writes the
    allowlist + source.json mirrors and flips cards to active."""
    root = Path(root)
    now_dt = now_dt or crawler.now_utc()
    now_iso = _now_iso(now_dt)
    if settings is None:
        _e, settings = load_frontiers(root)
    allowlist = crawler.load_allowlist(root)
    removals = crawler.load_removals(root)
    active_hosts = {normalize_host(h, True)
                    for c in allowlist.get("sources", [])
                    for h in c.get("hosts", [])}
    active_ids = {c["id"] for c in allowlist.get("sources", [])}
    promoted, skipped = [], []
    pending_cfgs = []
    for card in sorted(state.get("candidates", []),
                       key=lambda c: c.get("candidate_id", "")):
        if card.get("status") not in ("trial", "active"):
            continue
        qualify, reasons = evaluate_promotion(
            card, settings, removals, active_hosts, active_ids, now_dt)
        if not qualify:
            skipped.append({"host": card.get("host"), "reasons": reasons})
            continue
        cfg = _promoted_cfg(card, settings, active_ids | {c["id"] for c in pending_cfgs})
        pending_cfgs.append(cfg)
        promoted.append({"host": card["host"], "source_id": cfg["id"]})
        if apply:
            card["source_id"] = cfg["id"]
            card["promotion"] = {"auto": True, "promoted_at": now_iso,
                                 "provenance": list(card.get("provenance") or [])}
            card["reason_codes"] = ["promoted"]
            _transition(card, "active", now_iso, "auto_promoted")
    if apply and pending_cfgs:
        allowlist["sources"] = list(allowlist.get("sources", [])) + pending_cfgs
        crawler.write_json(root / "config" / "allowlist.json", allowlist)
        for cfg in pending_cfgs:
            crawler.write_source_json(root, cfg)
    return {"promoted": promoted, "skipped": skipped,
            "dry_run": not apply}


def expire(root, state, now_dt=None):
    """14 d trial / 30 d quarantine expiry (operational cleanup,
    not a growth cap; expired candidates may be re-probed)."""
    now_dt = now_dt or crawler.now_utc()
    now_iso = _now_iso(now_dt)
    changed = []
    for card in state.get("candidates", []):
        if card.get("status") == "trial":
            exp = crawler._parse_iso_z((card.get("trial") or {}).get("expires_at"))
            if exp is not None and now_dt >= exp:
                trial = card["trial"]
                trial["decision"] = "expired"
                trial["decided_at"] = now_iso
                _transition(card, "candidate", now_iso, "trial_expired")
                card["reason_codes"] = ["trial_expired"]
                changed.append({"host": card["host"], "from": "trial"})
        elif card.get("status") == "quarantined":
            until = crawler._parse_iso_z((card.get("quarantine") or {}).get("until"))
            if until is not None and now_dt >= until:
                card["quarantine"] = None
                card["reason_codes"] = []
                _transition(card, "candidate", now_iso, "quarantine_expired")
                changed.append({"host": card["host"], "from": "quarantined"})
    return {"expired": changed}


def demote(root, state, now_dt=None, apply=False, fetcher=None,
           settings=None):
    """Remove auto-promoted sources on removals matches (offline)
    or definitive new signal blocks (when a fetcher is given).
    Manual sources are never demoted here; source data removal
    follows TAKEDOWN.md (history rewrite), not this command."""
    root = Path(root)
    now_dt = now_dt or crawler.now_utc()
    now_iso = _now_iso(now_dt)
    if settings is None:
        _e, settings = load_frontiers(root)
    allowlist = crawler.load_allowlist(root)
    removals = crawler.load_removals(root)
    demoted, skipped = [], []
    remove_ids = set()
    for card in sorted(state.get("candidates", []),
                       key=lambda c: c.get("candidate_id", "")):
        promo = card.get("promotion") or {}
        if card.get("status") != "active" or not promo.get("auto"):
            continue
        reasons = []
        seeds = [s.get("url") for s in card.get("seed_observations", [])]
        probe_url = "https://%s/" % card["host"]
        if any(crawler.matches_removals(page_key(u), removals)
               for u in seeds + [probe_url] if u):
            reasons.append("removed_by_removals")
        if fetcher is not None and not reasons:
            _probe_seed(card, fetcher, now_dt, settings)
            sig = card.get("signals") or {}
            hard = sorted(set(sig.get("hard_blocks") or [])
                          - {"robots_unavailable"})
            if hard:
                reasons.extend(hard)
            # _probe_seed records definitive blocks (including a
            # seed disallow); robots_unavailable alone is transient
            # and filtered out above, so it never demotes here.
        if not reasons:
            skipped.append({"host": card["host"], "reasons": []})
            continue
        demoted.append({"host": card["host"],
                        "source_id": card.get("source_id"),
                        "reasons": sorted(set(reasons))})
        if apply:
            remove_ids.add(card.get("source_id"))
            card["demoted_source_id"] = card.get("source_id")
            _transition(card, "demoted", now_iso, sorted(set(reasons))[0])
            card["reason_codes"] = sorted(set(reasons))
    if apply and remove_ids:
        allowlist["sources"] = [c for c in allowlist.get("sources", [])
                                if c["id"] not in remove_ids]
        crawler.write_json(root / "config" / "allowlist.json", allowlist)
    return {"demoted": demoted, "skipped": skipped, "dry_run": not apply}


def validate_state(state):
    errors = []
    def scan(obj):
        if isinstance(obj, dict):
            if set(obj) & (crawler.PROHIBITED_FIELDS | {"snippet"}):
                return True
            return any(scan(v) for v in obj.values())
        if isinstance(obj, list):
            return any(scan(v) for v in obj)
        return False
    if state.get("schema_version") != CANDIDATES_SCHEMA:
        errors.append("candidates schema_version != %d" % CANDIDATES_SCHEMA)
    if scan(state):
        errors.append("candidates: prohibited field present")
    seen = set()
    for card in state.get("candidates", []):
        host = card.get("host")
        if card.get("status") not in STATUSES:
            errors.append("%s: bad status" % host)
        if card.get("license_status") not in ("declared", "unknown"):
            errors.append("%s: bad license_status" % host)
        if not ((card.get("license") or {}).get("attribution") or "").strip():
            errors.append("%s: empty attribution" % host)
        if host in seen:
            errors.append("%s: duplicate host" % host)
        seen.add(host)
        auto = card.get("auto_discovery")
        if auto is not None:
            if not isinstance(auto, dict) \
                    or not str(auto.get("seed_url") or "").startswith("https://") \
                    or not isinstance(auto.get("inferred_prefixes"), list) \
                    or not auto.get("inferred_prefixes"):
                errors.append("%s: bad auto_discovery" % host)
    return errors


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(prog="prospect.py")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("discover", help="prospecting pass (offline by default)")
    p.add_argument("--now", default=None)
    p.add_argument("--fetch-signals", action="store_true",
                   help="probe robots (+seed page) for candidates")
    p.add_argument("--fetch-discovery-docs", action="store_true",
                   help="with --fetch-signals: also probe sitemap/llms.txt")
    p.add_argument("--no-frontier", action="store_true")
    p.add_argument("--no-outbound", action="store_true")
    p.add_argument("--query-misses", default=None,
                   help="optional JSON file with candidate URLs (query text ignored)")
    p.add_argument("--seed-list", default=None,
                   help="optional operator seed list (txt: one URL/domain "
                        "per line; or JSON urls/seeds list)")
    p.add_argument("--auto-candidates", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="materialise inferred seeds for outbound-only "
                        "hosts (default on; --no-auto-candidates disables)")
    p.add_argument("--artifacts", default=None,
                   help="crawl artifacts dir (result.json external_outlinks)")
    p.add_argument("--host", default=None)
    p.add_argument("--limit", type=int, default=None,
                   help="with --fetch-signals: max candidates to probe")
    p.add_argument("--dry-run", action="store_true",
                   help="compute and print, do not write candidates.json")

    p = sub.add_parser("trial", help="capped ephemeral trial crawl")
    p.add_argument("--now", default=None)
    p.add_argument("--host", default=None)
    p.add_argument("--all-eligible", action="store_true",
                   help="trial the next eligible batch from the queue "
                        "(priority-ordered; see --batch)")
    p.add_argument("--batch", type=int, default=None,
                   help="max hosts to trial this run (operational batch; "
                        "default settings.trial_batch_size)")
    p.add_argument("--max-seconds", type=float, default=None,
                   help="wall-clock budget: stop starting new trials "
                        "after this many seconds (rest deferred)")
    p.add_argument("--max-pages", type=int, default=None)

    p = sub.add_parser("promote", help="auto-promote qualifying trials")
    p.add_argument("--now", default=None)
    p.add_argument("--apply", action="store_true",
                   help="write allowlist changes (default: dry-run)")

    p = sub.add_parser("expire", help="expire stale trials/quarantines")
    p.add_argument("--now", default=None)
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("demote", help="demote auto-promoted sources")
    p.add_argument("--now", default=None)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--fetch-signals", action="store_true")

    p = sub.add_parser("validate", help="validate _state/candidates.json")
    args = ap.parse_args(argv)
    root = Path(args.root)
    try:
        if args.cmd == "validate":
            state = load_state(root)
            errors = validate_state(state)
            print(json.dumps({"ok": not errors, "errors": errors},
                             ensure_ascii=False, indent=2, sort_keys=True))
            return 1 if errors else 0
        now_dt = _parse_now(getattr(args, "now", None))
        _entries, settings = load_frontiers(root)
        if args.cmd == "discover":
            state, summary = discover(
                root, now_dt, include_frontier=not args.no_frontier,
                include_outbound=not args.no_outbound,
                query_misses_path=args.query_misses,
                seed_list_path=args.seed_list,
                materialize_auto_seeds_flag=args.auto_candidates,
                artifacts_dir=args.artifacts,
                settings=settings,
                fetch_signals=args.fetch_signals,
                fetch_discovery_docs=args.fetch_discovery_docs,
                host_filter=args.host, limit=args.limit)
            if not args.dry_run:
                save_state(root, state, now_dt)
            summary["dry_run"] = bool(args.dry_run)
            print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        state = load_state(root)
        if args.cmd == "trial":
            if not args.host and not args.all_eligible:
                print("trial requires --host or --all-eligible", file=sys.stderr)
                return 2
            fetcher = _default_fetcher(settings)
            fingerprints = load_index_fingerprints(root)
            batch_info = None
            if args.host:
                hosts = [args.host]
            else:
                batch_info = select_trial_batch(
                    state, now_dt, batch_size=args.batch,
                    hosts_state=_load_hosts_state(root),
                    settings=settings)
                hosts = list(batch_info["selected"])
            deadline = (time.monotonic() + float(args.max_seconds)
                        if args.max_seconds is not None else None)
            results = []
            deferred_extra = []
            for idx, h in enumerate(hosts):
                if deadline is not None and time.monotonic() >= deadline:
                    deferred_extra = hosts[idx:]
                    break
                try:
                    card = run_trial(root, state, h, fetcher=fetcher,
                                     now_dt=now_dt,
                                     max_pages=args.max_pages,
                                     settings=settings,
                                     fingerprints=fingerprints)
                    results.append({"host": h, "status": card.get("status"),
                                    "decision": (card.get("trial") or {}).get("decision"),
                                    "score": (card.get("trial") or {}).get("score")})
                except ValueError as ex:
                    results.append({"host": h, "error": str(ex)})
            save_state(root, state, now_dt)
            payload = {"trials": results}
            if batch_info is not None:
                payload["batch"] = {
                    "selected": batch_info["selected"],
                    "deferred": list(batch_info["deferred"])
                    + deferred_extra,
                    "skipped": batch_info["skipped"],
                    "batch_size": batch_info["batch_size"],
                }
            print(json.dumps(payload, ensure_ascii=False,
                             indent=2, sort_keys=True))
            return 0
        if args.cmd == "promote":
            result = promote(root, state, now_dt=now_dt, settings=settings,
                             apply=bool(args.apply))
            if args.apply:
                save_state(root, state, now_dt)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.cmd == "expire":
            work = copy.deepcopy(state)
            result = expire(root, work, now_dt=now_dt)
            if not args.dry_run:
                save_state(root, work, now_dt)
            result["dry_run"] = bool(args.dry_run)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.cmd == "demote":
            fetcher = _default_fetcher(settings) if args.fetch_signals else None
            result = demote(root, state, now_dt=now_dt, apply=bool(args.apply),
                            fetcher=fetcher, settings=settings)
            if args.apply:
                save_state(root, state, now_dt)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
    except Exception as ex:
        print("prospect: %s" % ex, file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
