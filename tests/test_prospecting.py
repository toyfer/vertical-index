#!/usr/bin/env python3
"""S1 auto-discovery tests (scripts/prospect.py): prospecting,
candidate dedupe, trial limits/signals/quality, expiry,
auto-promotion/demotion, no-body/PII hygiene, determinism and
cap-free growth. No network: every fetch goes through a fake."""
import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import crawler
import prospect
from urlnorm import normalize_host

NOW = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def html_page(title, body, meta_desc=None, robots_meta=None):
    meta = ""
    if meta_desc:
        meta += '<meta name="description" content="%s">' % meta_desc
    if robots_meta:
        meta += '<meta name="robots" content="%s">' % robots_meta
    return ("<html><head><title>%s</title>%s</head><body>%s</body></html>"
            % (title, meta, body))


def good_page(title, links=(), extra=""):
    links_html = "".join('<p><a href="%s">next</a></p>' % u for u in links)
    body = ("<h1>%s</h1><p>%s is a well documented topic with a substantial "
            "introduction paragraph that explains the basics clearly.</p>"
            "<h2>Install</h2><p>Install the steps by following the "
            "step by step installation instructions given here.</p>%s%s"
            % (title, title, links_html, extra))
    return html_page(title, body,
                     meta_desc="%s documentation overview" % title)


class FakeFetcher:
    """Pages keyed by exact URL; per-host robots override."""

    def __init__(self, pages=None, robots=None):
        # robots: host -> (status, text, headers)
        self.pages = pages or {}
        self.robots = robots or {}
        self.fetched = []

    def fetch(self, url, max_bytes=None, headers=None):
        self.fetched.append(url)
        if url.endswith("/robots.txt"):
            host = normalize_host(url.split("/")[2], True)
            status, text, hdrs = self.robots.get(
                host, (200, "User-agent: *\nAllow: /\n", {}))
            h = {"content-type": "text/plain"}
            h.update(hdrs)
            return crawler.FetchResult(
                status=status, final_url=url, headers=h,
                body=(text or "").encode())
        page = self.pages.get(url)
        if page is None:
            return crawler.FetchResult(status=404, final_url=url,
                                       body=b"not found")
        if isinstance(page, crawler.FetchResult):
            return page
        status, body, hdrs = page
        return crawler.FetchResult(
            status=status, final_url=url, headers=hdrs,
            body=body.encode() if isinstance(body, str) else body)


def fast(fetcher):
    return crawler.RateLimitedFetcher(fetcher, default_delay=1.0,
                                      sleep_fn=lambda _s: None)


def example_cfg():
    return {
        "id": "example",
        "name": "Example Docs",
        "hosts": ["docs.example"],
        "languages": ["en"],
        "status": "active",
        "version": "current",
        "license": {"id": "CC-BY-4.0", "url": "https://example.com/license",
                    "attribution": "Example"},
        "seeds": ["https://docs.example/3/"],
        "path_prefixes": ["/3/"],
        "strip_www": True,
        "trailing_slash": "strip",
        "max_pages": 50,
        "max_response_bytes": 2000000,
        "rate_limit": {"delay_seconds": 1.0, "timeout_seconds": 18},
    }


def good_site(host="good.example"):
    base = "https://%s/docs" % host
    pages = {}
    childs = ["%s/%s" % (base, c) for c in "abcd"]
    pages[base] = (200, good_page("Docs Home", links=childs), {})
    for i, u in enumerate(childs):
        pages[u] = (200, good_page("Page %d" % i), {})
    return pages


class ProspectCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir(parents=True)
        self.write_allowlist([example_cfg()])
        (self.root / "removals.json").write_text(
            json.dumps({"schema_version": 1, "removals": []}), encoding="utf-8")
        self.settings = prospect._merged_settings(None)

    def tearDown(self):
        self.tmp.cleanup()

    def write_allowlist(self, sources):
        data = {"schema_version": 2, "snippet_max_chars": 240,
                "ua": crawler.UA, "sources": sources}
        (self.root / "config" / "allowlist.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")

    def write_frontiers(self, entries, settings=None):
        data = {"schema_version": 1,
                "settings": settings or prospect.DEFAULT_SETTINGS,
                "categories": [{"id": "test", "name": "Test",
                                "entries": entries}]}
        (self.root / "config" / "frontiers.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")

    def frontier_good(self):
        self.write_frontiers([{"name": "Good Docs",
                               "url": "https://good.example/docs/",
                               "path_prefixes": ["/docs/"],
                               "languages": ["en"]}])

    def card(self, state, host):
        for c in state["candidates"]:
            if c["host"] == host:
                return c
        self.fail("no card for %s" % host)

    def discover_good(self):
        self.frontier_good()
        state, summary = prospect.discover(self.root, NOW, settings=self.settings)
        return state, summary


class TestFrontierConfig(ProspectCase):
    def test_rejects_http_and_llms_full_and_private(self):
        for bad in ("http://good.example/docs/",          # not https
                    "https://good.example/llms-full.txt",  # full text
                    "https://127.0.0.1/docs/"):            # non-public
            with self.subTest(url=bad):
                self.write_frontiers([{"name": "Bad", "url": bad}])
                with self.assertRaises(ValueError):
                    prospect.load_frontiers(self.root)

    def test_missing_file_gives_defaults(self):
        entries, settings = prospect.load_frontiers(self.root)
        self.assertEqual(entries, [])
        self.assertEqual(settings["trial_days"], 14)
        self.assertEqual(settings["quarantine_days"], 30)


class TestDiscover(ProspectCase):
    def test_backfill_frontier_and_dedupe(self):
        state, _ = self.discover_good()
        active = self.card(state, "docs.example")
        self.assertEqual(active["status"], "active")
        self.assertEqual(active["source_id"], "example")
        self.assertIn("manual_seed", active["provenance"])
        cand = self.card(state, "good.example")
        self.assertEqual(cand["status"], "candidate")
        self.assertIn("frontier_list", cand["provenance"])
        self.assertEqual(cand["frontiers"], ["test"])
        self.assertEqual(cand["license_status"], "unknown")
        self.assertEqual(cand["license"]["attribution"], "good.example")
        # host appearing only as www variant dedupes onto same card
        prospect.observe(state, "www.good.example", NOW, "frontier_list",
                         seed_url="https://www.good.example/docs/")
        self.assertEqual(
            sum(1 for c in state["candidates"] if c["host"] == "good.example"), 1)

    def test_outbound_from_manifest_and_conditional(self):
        mdir = self.root / "sources" / "example"
        mdir.mkdir(parents=True)
        (mdir / "manifest.json").write_text(json.dumps({"versions": [{
            "skipped_items": [{"url": "https://external.example/page",
                               "reason": "allowlist_out"}]}]}), encoding="utf-8")
        sdir = self.root / "_state"
        sdir.mkdir(parents=True)
        (sdir / "conditional.json").write_text(json.dumps({
            "schema_version": 1, "sources": {"example": {
                "https://docs.example/3/": {
                    "etag": '"x"', "final_url": "https://docs.example/3/",
                    "links": ["https://second.example/a"]}}}}), encoding="utf-8")
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        ext = self.card(state, "external.example")
        self.assertIn("outbound_link", ext["provenance"])
        self.assertEqual(ext["inlinks"][0]["source_id"], "example")
        self.card(state, "second.example")

    def test_config_prefixes_survive_repeated_refresh(self):
        # Regression (live S1 cycle): _config_prefixes is popped on
        # the first refresh, so the post-probe second refresh dropped
        # config-only prefixes (e.g. /ref/, sqlite's /), and inference
        # from discovered/sitemap examples added junk (/ , /about/).
        self.write_frontiers([{"name": "Good Docs",
                               "url": "https://good.example/docs/",
                               "path_prefixes": ["/docs/", "/ref/"]}])
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        card = self.card(state, "good.example")
        prospect.observe(state, "good.example", NOW, "outbound_link",
                         origin_url="https://docs.example/3/",
                         target_url="https://good.example/")
        prospect.observe(state, "good.example", NOW, "outbound_link",
                         origin_url="https://docs.example/3/",
                         target_url="https://good.example/about/team")
        prospect._refresh_card_derived(card)
        prospect._refresh_card_derived(card)
        self.assertEqual(card["path_prefixes"], ["/docs/", "/ref/"])

    def test_infer_path_prefixes_directory_semantics(self):
        # Directory seeds contribute their full path; file-like
        # seeds contribute the parent directory (live S1 finding:
        # /doc/stable/book/ must not widen to /doc/stable/).
        got = prospect.infer_path_prefixes([
            "https://doc.example/doc/stable/book/",
            "https://doc.example/doc/stable/book",
            "https://doc.example/docs.html",
            "https://doc.example/rfc/rfc9110.html",
            "https://doc.example/3/",
            "https://doc.example/",
        ])
        self.assertEqual(got, ["/", "/3/", "/doc/stable/book/", "/rfc/"])

    def test_query_miss_urls_only_never_query_text(self):
        qfile = self.root / "misses.json"
        qfile.write_text(json.dumps({"misses": [{
            "query": "secret person z person@example.com find docs",
            "candidate_urls": ["https://good.example/docs/"]}]}), encoding="utf-8")
        state, _ = prospect.discover(self.root, NOW, settings=self.settings,
                                     query_misses_path=qfile)
        self.card(state, "good.example")
        prospect.save_state(self.root, state, NOW)
        text = (self.root / "_state" / "candidates.json").read_text(encoding="utf-8")
        self.assertNotIn("secret person", text)
        self.assertNotIn("person@example.com", text)

    def test_removals_guard_rejects_candidate(self):
        (self.root / "removals.json").write_text(json.dumps({
            "schema_version": 1,
            "removals": [{"url": "https://good.example/docs/"}]}), encoding="utf-8")
        state, _ = self.discover_good()
        cand = self.card(state, "good.example")
        self.assertEqual(cand["status"], "rejected")
        self.assertEqual(cand["reason_codes"], ["removed_by_removals"])

    def test_deterministic_repeated_discover(self):
        state, _ = self.discover_good()
        prospect.save_state(self.root, state, NOW)
        first = (self.root / "_state" / "candidates.json").read_bytes()
        state2, _ = prospect.discover(self.root, NOW, settings=self.settings)
        prospect.save_state(self.root, state2, NOW)
        second = (self.root / "_state" / "candidates.json").read_bytes()
        self.assertEqual(first, second)


class TestTrial(ProspectCase):
    def test_simhash64_golden_values(self):
        # Pin fingerprints: the hash-once optimization must not drift.
        self.assertEqual(prospect.simhash64(""), 0)
        self.assertEqual(prospect.simhash64("hello world"),
                         7085892545008954219)
        self.assertEqual(
            prospect.simhash64(
                "Node.js API fs.readFile reads a file asynchronously"),
            9351768647585933010)
        self.assertEqual(
            prospect.simhash64("日本語のドキュメント見出しテキストです"),
            11219538456450281760)

    def trial_good(self, pages=None, robots=None, host="good.example"):
        state, _ = self.discover_good()
        fetcher = FakeFetcher(pages if pages is not None else good_site(host),
                              robots=robots)
        card = prospect.run_trial(self.root, state, host, fetcher=fast(fetcher),
                                  now_dt=NOW, settings=self.settings,
                                  fingerprints={"page_hashes": set(),
                                                "simhashes": set()})
        return state, card, fetcher

    def test_good_site_qualifies_license_unknown_ok(self):
        _state, card, fetcher = self.trial_good()
        self.assertEqual(card["status"], "trial")
        self.assertEqual(card["trial"]["decision"], "qualify")
        self.assertEqual(card["license_status"], "unknown")  # policy C
        self.assertGreaterEqual(card["trial"]["pages_fetched"], 3)
        self.assertLessEqual(card["trial"]["pages_fetched"], 20)
        page_fetches = [u for u in fetcher.fetched if not u.endswith("robots.txt")]
        self.assertLessEqual(len(page_fetches), 25)

    def test_trial_cap_respected(self):
        state, _ = self.discover_good()
        fetcher = FakeFetcher(good_site())
        card = prospect.run_trial(self.root, state, "good.example",
                                  fetcher=fast(fetcher), now_dt=NOW,
                                  max_pages=2, settings=self.settings,
                                  fingerprints={"page_hashes": set(),
                                                "simhashes": set()})
        self.assertEqual(card["trial"]["pages_cap"], 2)
        self.assertLessEqual(card["trial"]["pages_fetched"], 2)
        with self.assertRaises(ValueError):
            prospect.run_trial(self.root, state, "good.example",
                               fetcher=fast(fetcher), now_dt=NOW,
                               max_pages=31, settings=self.settings)

    def test_robots_disallowed_and_unavailable_fail_closed(self):
        _s, card, fetcher = self.trial_good(
            robots={"good.example": (200, "User-agent: *\nDisallow: /\n", {})})
        self.assertEqual(card["status"], "quarantined")
        self.assertIn("robots_disallowed", card["reason_codes"])
        self.assertEqual(
            [u for u in fetcher.fetched if not u.endswith("robots.txt")], [])
        _s2, card2, _f2 = self.trial_good(
            robots={"good.example": (500, "boom", {})})
        self.assertEqual(card2["status"], "quarantined")
        self.assertIn("robots_unavailable", card2["reason_codes"])

    def test_reprobe_clears_stale_blocks(self):
        # A candidate quarantined by an earlier probe must be able
        # to clear its blocks when signals change (seed fixed to an
        # allowed path -- the live nodejs.org case).
        state, _ = self.discover_good()
        card = self.card(state, "good.example")
        blocked = FakeFetcher(good_site(), robots={
            "good.example": (200, "User-agent: *\nDisallow: /\n", {})})
        prospect._probe_seed(card, fast(blocked), NOW, self.settings)
        self.assertIn("robots_disallowed", card["signals"]["hard_blocks"])
        allowed = FakeFetcher(good_site())
        prospect._probe_seed(card, fast(allowed), NOW, self.settings)
        self.assertEqual(card["signals"]["hard_blocks"], [])
        self.assertEqual(card["signals"]["robots"]["verdict"], "allowed")

    def test_noindex_and_login_and_tdm_blocks(self):
        pages = good_site()
        pages["https://good.example/docs"] = (
            200, html_page("Docs", "<h1>Docs</h1><p>sign in to continue "
                                   "reading this documentation now</p>",
                           robots_meta="noindex"), {})
        _s, card, _f = self.trial_good(pages=pages)
        self.assertEqual(card["status"], "quarantined")
        self.assertTrue({"noindex"} & set(card["reason_codes"]))

        pages = good_site()
        pages["https://good.example/docs"] = (
            200, html_page("Docs", "<h1>Docs</h1><p>Please sign in to "
                                   "continue to view the full documentation.</p>"), {})
        _s, card, _f = self.trial_good(pages=pages)
        self.assertEqual(card["status"], "quarantined")
        self.assertIn("login_wall", card["reason_codes"])

        pages = good_site()
        pages["https://good.example/docs"] = (
            200, good_page("Docs Home", links=["https://good.example/docs/a"]),
            {"tdm-reservation": "1"})
        _s, card, _f = self.trial_good(pages=pages)
        self.assertEqual(card["status"], "quarantined")
        self.assertIn("tdm_optout", card["reason_codes"])
        self.assertTrue(card["signals"]["tdm_signals"])

    def test_low_quality_quarantines(self):
        pages = {"https://good.example/docs": (200, html_page(
            "Thin", "<p>tiny</p><p><a href='https://good.example/docs/a'>a</a></p>"), {})}
        pages["https://good.example/docs/a"] = (200, html_page("Thin A", "<p>tiny</p>"), {})
        _s, card, _f = self.trial_good(pages=pages)
        self.assertEqual(card["status"], "quarantined")
        self.assertIn("low_heading_ratio", card["reason_codes"])

    def test_mosaic_overrun_quarantines(self):
        sections = "".join(
            "<h2>Section %d</h2><p>%s %d paragraph text that is long enough "
            "to count as a real snippet for this section.</p>"
            % (i, "word" * 5, i) for i in range(60))
        pages = {"https://good.example/docs": (200, html_page(
            "Long", "<h1>Long</h1>" + sections), {})}
        _s, card, _f = self.trial_good(pages=pages)
        self.assertEqual(card["status"], "quarantined")
        self.assertIn("mosaic_overrun", card["reason_codes"])

    def test_no_body_or_snippet_persisted(self):
        pages = good_site()
        pages["https://good.example/docs/a"] = (200, good_page(
            "Page 0", extra="<p>ZEBRA-UNIQUE-BODY-SENTENCE-12345 and mail "
                            "someone@example.com here.</p>"), {})
        state, card, _f = self.trial_good(pages=pages)
        prospect.save_state(self.root, state, NOW)
        text = (self.root / "_state" / "candidates.json").read_text(encoding="utf-8")
        self.assertNotIn("ZEBRA-UNIQUE-BODY-SENTENCE-12345", text)
        self.assertNotIn("someone@example.com", text)
        self.assertEqual(prospect.validate_state(state), [])

    def test_trial_does_not_touch_index_tree(self):
        self.discover_good()
        before = {}
        for p in sorted(self.root.rglob("*")):
            if p.is_file():
                before[str(p.relative_to(self.root))] = p.read_bytes()
        fetcher = FakeFetcher(good_site())
        state, _summary = prospect.discover(self.root, NOW, settings=self.settings)
        card = prospect.run_trial(self.root, state, "good.example",
                                  fetcher=fast(fetcher), now_dt=NOW,
                                  settings=self.settings,
                                  fingerprints={"page_hashes": set(),
                                                "simhashes": set()})
        self.assertEqual(card["status"], "trial")
        after = {}
        for p in sorted(self.root.rglob("*")):
            if p.is_file():
                after[str(p.relative_to(self.root))] = p.read_bytes()
        self.assertEqual(before, after)  # nothing written at all

    def test_near_duplicate_vs_index_quarantines(self):
        # Indexed page whose title/headings/snippet surrogate is
        # identical to every "Page 0" trial page below.
        recs = [
            {"canonical_url": "https://docs.example/3/page",
             "title": "Page 0", "heading_path": ["Page 0"],
             "heading": "Page 0",
             "snippet": "Page 0 documentation overview",
             "page_hash": "0" * 64},
            {"canonical_url": "https://docs.example/3/page",
             "title": "Page 0", "heading_path": ["Page 0", "Install"],
             "heading": "Install",
             "snippet": "Install the steps by following the step by step "
                        "installation instructions given here.",
             "page_hash": "0" * 64},
        ]
        vdir = self.root / "sources" / "example" / "versions" / "current"
        vdir.mkdir(parents=True)
        (vdir / "docs.jsonl.gz").write_bytes(crawler.gzip_bytes(
            "".join(json.dumps(r) + "\n" for r in recs).encode()))
        pages = good_site()
        for c in "abcd":
            pages["https://good.example/docs/%s" % c] = (200, good_page("Page 0"), {})
        state, _ = self.discover_good()
        fetcher = FakeFetcher(pages)
        card = prospect.run_trial(self.root, state, "good.example",
                                  fetcher=fast(fetcher), now_dt=NOW,
                                  settings=self.settings)  # real fingerprints
        # Page 0 duplicates the indexed page; with only a few trial
        # pages the ratio is high enough (or quality otherwise fails
        # on near_duplicate) that it must not qualify cleanly.
        self.assertNotEqual(card["trial"]["decision"], "qualify")
        self.assertGreaterEqual(
            card["trial"]["quality"]["near_duplicate_pages"], 1)


class TestMaxSnippetAndExternalLinks(ProspectCase):
    def _cfg(self):
        cfg = example_cfg()
        cfg["hosts"] = ["good.example"]
        cfg["path_prefixes"] = ["/"]
        cfg["seeds"] = ["https://good.example/docs"]
        cfg["rate_limit"] = {"delay_seconds": 1.0, "timeout_seconds": 18}
        return cfg

    def test_max_snippet_caps_and_zero_skips(self):
        long_para = "word " * 60
        pages = {"https://good.example/docs": (200, html_page(
            "Docs", "<h1>Docs</h1><p>%s</p>" % long_para,
            robots_meta="max-snippet:10"), {})}
        result = crawler.crawl_source(self._cfg(), fast(FakeFetcher(pages)))
        self.assertEqual(len(result["records"]), 1)
        self.assertLessEqual(len(result["records"][0]["snippet"]), 10)

        pages["https://good.example/docs"] = (200, html_page(
            "Docs", "<h1>Docs</h1><p>%s</p>" % long_para,
            robots_meta="max-snippet:0"), {})
        result = crawler.crawl_source(self._cfg(), fast(FakeFetcher(pages)))
        self.assertEqual(result["records"], [])
        self.assertEqual(result["skipped_counter"].get("nosnippet"), 1)

    def test_external_outlinks_collected_not_followed(self):
        pages = {"https://good.example/docs": (200, good_page(
            "Docs", links=["https://external.example/x",
                           "https://good.example/docs/a"]), {})}
        pages["https://good.example/docs/a"] = (200, good_page("A"), {})
        fetcher = FakeFetcher(pages)
        result = crawler.crawl_source(self._cfg(), fast(fetcher))
        targets = [o["target_url"] for o in result["external_outlinks"]]
        self.assertIn("https://external.example/x", targets)
        self.assertNotIn("https://good.example/docs/a", targets)
        self.assertNotIn("https://external.example/x", fetcher.fetched)
        origins = {o["origin_url"] for o in result["external_outlinks"]}
        self.assertTrue(origins)


class TestPromoteExpireDemote(ProspectCase):
    def _qualified(self):
        state, _ = self.discover_good()
        fetcher = FakeFetcher(good_site())
        card = prospect.run_trial(self.root, state, "good.example",
                                  fetcher=fast(fetcher), now_dt=NOW,
                                  settings=self.settings,
                                  fingerprints={"page_hashes": set(),
                                                "simhashes": set()})
        self.assertEqual(card["trial"]["decision"], "qualify")
        return state, card

    def test_promote_dry_run_then_apply(self):
        state, card = self._qualified()
        before = (self.root / "config" / "allowlist.json").read_bytes()
        res = prospect.promote(self.root, state, now_dt=NOW,
                               settings=self.settings, apply=False)
        self.assertTrue(res["dry_run"])
        self.assertEqual([p["host"] for p in res["promoted"]], ["good.example"])
        self.assertEqual((self.root / "config" / "allowlist.json").read_bytes(), before)

        res = prospect.promote(self.root, state, now_dt=NOW,
                               settings=self.settings, apply=True)
        self.assertEqual([p["source_id"] for p in res["promoted"]], ["good-example"])
        allowlist = json.loads((self.root / "config" / "allowlist.json").read_text())
        by_id = {c["id"]: c for c in allowlist["sources"]}
        self.assertEqual(len(by_id), 2)
        self.assertEqual(by_id["example"], example_cfg())  # existing untouched
        new = by_id["good-example"]
        self.assertEqual(new["hosts"], ["good.example"])
        self.assertEqual(new["license"]["id"], "unknown")  # policy C fallback
        self.assertTrue(new["license"]["attribution"])
        self.assertIn("https://good.example/docs", new["seeds"])
        mirror = json.loads((self.root / "sources" / "good-example" / "source.json").read_text())
        self.assertEqual(mirror, new)
        self.assertEqual(card["status"], "active")
        self.assertTrue(card["promotion"]["auto"])
        # idempotent: a second apply promotes nothing more
        res2 = prospect.promote(self.root, state, now_dt=NOW,
                                settings=self.settings, apply=True)
        self.assertEqual(res2["promoted"], [])
        allowlist2 = json.loads((self.root / "config" / "allowlist.json").read_text())
        self.assertEqual(len(allowlist2["sources"]), 2)

    def test_promote_gate_rejects_unqualified(self):
        state, _ = self.discover_good()
        card = self.card(state, "good.example")
        qualify, reasons = prospect.evaluate_promotion(
            card, self.settings, [], set(), set(), NOW)
        self.assertFalse(qualify)
        self.assertIn("not_trialed", reasons)

    def test_expiry_trial_14d_quarantine_30d(self):
        state, card = self._qualified()
        self.assertEqual(card["trial"]["expires_at"], "2027-01-15T00:00:00Z")
        out = prospect.expire(self.root, state, now_dt=NOW + timedelta(days=15))
        self.assertEqual(out["expired"], [{"host": "good.example", "from": "trial"}])
        self.assertEqual(card["status"], "candidate")
        # quarantine expiry
        card["status"] = "quarantined"
        card["quarantine"] = {"reason": "x", "since": "2027-01-01T00:00:00Z",
                              "until": "2027-01-31T00:00:00Z"}
        out = prospect.expire(self.root, state, now_dt=NOW + timedelta(days=31))
        self.assertEqual(out["expired"], [{"host": "good.example", "from": "quarantined"}])
        self.assertEqual(card["status"], "candidate")

    def test_demote_only_auto_promoted_on_removals(self):
        state, card = self._qualified()
        prospect.promote(self.root, state, now_dt=NOW,
                         settings=self.settings, apply=True)
        (self.root / "removals.json").write_text(json.dumps({
            "schema_version": 1,
            "removals": [{"url": "https://good.example/docs/"}]}), encoding="utf-8")
        res = prospect.demote(self.root, state, now_dt=NOW, apply=False,
                              settings=self.settings)
        self.assertEqual([d["host"] for d in res["demoted"]], ["good.example"])
        res = prospect.demote(self.root, state, now_dt=NOW, apply=True,
                              settings=self.settings)
        self.assertEqual(len(res["demoted"]), 1)
        allowlist = json.loads((self.root / "config" / "allowlist.json").read_text())
        self.assertEqual([c["id"] for c in allowlist["sources"]], ["example"])
        self.assertEqual(card["status"], "demoted")

    def test_cap_free_growth_many_candidates(self):
        entries = [{"name": "H%d" % i, "url": "https://h%d.example/docs/" % i}
                   for i in range(25)]
        self.write_frontiers(entries)
        state, summary = prospect.discover(self.root, NOW, settings=self.settings)
        self.assertGreaterEqual(summary["candidates"], 25)
        # Hand-build 25 qualifying trial cards: promotion must list
        # all of them -- no count/size gate exists.
        quality = {"extractable_pages": 5, "extractable_ratio": 1.0,
                   "sections": 10, "snippet_ratio": 1.0, "heading_ratio": 1.0,
                   "near_duplicate_pages": 0, "near_duplicate_ratio": 0.0,
                   "mosaic_dropped_sections": 0, "mosaic_overrun_pages": 0,
                   "mosaic_drop_ratio": 0.0, "languages": ["en"], "score": 0.9}
        for c in state["candidates"]:
            if c["status"] == "candidate":
                c["status"] = "trial"
                c["signals"]["robots"] = {"verdict": "allowed",
                                          "fetched_at": "2027-01-01T00:00:00Z",
                                          "http_status": 200, "sha256": "x"}
                c["trial"] = {"decision": "qualify",
                              "expires_at": "2027-01-15T00:00:00Z",
                              "quality": quality, "score": 0.9}
        res = prospect.promote(self.root, state, now_dt=NOW,
                               settings=self.settings, apply=False)
        self.assertEqual(len(res["promoted"]), 25)


class TestBroadAutoDiscovery(ProspectCase):
    """Unbounded frontier: every discovered public host persists
    and is queued; auto seeds are inferred from inbound links;
    priority only orders the per-run trial batch."""

    def _write_conditional(self, links_by_host):
        # links: source "example" pages -> external targets
        entries = {}
        for i, (host, urls) in enumerate(sorted(links_by_host.items())):
            origin = "https://docs.example/3/origin%d" % i
            entries["https://docs.example/3/origin%d" % i] = {
                "etag": '"x"', "final_url": origin,
                "links": list(urls)}
        sdir = self.root / "_state"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "conditional.json").write_text(json.dumps({
            "schema_version": 1, "sources": {"example": entries}}),
            encoding="utf-8")

    def test_all_outbound_hosts_persist_with_auto_seeds(self):
        self._write_conditional({
            "docs.other.example": [
                "https://docs.other.example/guide/start",
                "https://docs.other.example/guide/next",
                "https://docs.other.example/guide/deep/page"],
            "github.com": ["https://github.com/some/project",
                           "https://github.com/other/repo"],
            "obscure.example": ["https://obscure.example/only"],
            "self.example": ["https://docs.example/3/selflink"],
        })
        state, summary = prospect.discover(self.root, NOW,
                                           settings=self.settings)
        # No category exclusion: platform and obscure hosts persist.
        gh = self.card(state, "github.com")
        self.assertIn("outbound_link", gh["provenance"])
        self.assertTrue(gh["auto_discovery"]["seed_url"].startswith("https://"))
        self.assertEqual(gh["auto_discovery"]["inferred_prefixes"], ["/"])
        self.card(state, "obscure.example")
        docs = self.card(state, "docs.other.example")
        self.assertEqual(docs["path_prefixes"], ["/guide/"])
        self.assertIn("auto_candidate", docs["provenance"])
        self.assertEqual(summary["observations"]["auto_seeds"], 3)
        # Self-links are not candidate evidence.
        active = self.card(state, "docs.example")
        self.assertEqual(active.get("inlinks"), [])
        self.assertEqual(prospect.validate_state(state), [])

    def test_infer_auto_seed_clusters_and_https_upgrade(self):
        seed, prefixes, stats = prospect.infer_auto_seed([
            "https://developer.example/docs/devtools/css",
            "https://developer.example/docs/extensions/page",
            "https://developer.example/docs/home",
            "http://developer.example/about"])
        self.assertEqual(prefixes, ["/docs/"])
        self.assertTrue(seed.startswith("https://developer.example/docs/"))
        # Root-file cluster (PEP-style) -> "/" scope, real target seed.
        seed, prefixes, _s = prospect.infer_auto_seed([
            "https://peps.example/pep-0001",
            "https://peps.example/pep-0008",
            "https://peps.example/pep-0020"])
        self.assertEqual(prefixes, ["/"])
        self.assertTrue(seed.startswith("https://peps.example/pep-"))
        # http-only targets upgrade to an https seed (trial probes it).
        seed, prefixes, _s = prospect.infer_auto_seed([
            "http://old.example/manuals/start.html"])
        self.assertEqual(seed, "https://old.example/manuals/start.html")
        self.assertEqual(prefixes, ["/"])
        # No usable target -> no seed (card stays queued, unseeded).
        seed, prefixes, _s = prospect.infer_auto_seed(
            ["mailto:someone@example.com"])
        self.assertIsNone(seed)
        self.assertEqual(prefixes, [])

    def test_seed_list_txt_and_json(self):
        txt = self.root / "seeds.txt"
        txt.write_text("# comment\nlisted.example/docs/\n"
                       "http://plain.example/guide\n"
                       "127.0.0.1/private\n", encoding="utf-8")
        state, summary = prospect.discover(
            self.root, NOW, settings=self.settings, seed_list_path=txt)
        listed = self.card(state, "listed.example")
        self.assertIn("seed_list", listed["provenance"])
        self.assertEqual(listed["path_prefixes"], ["/docs/"])
        plain = self.card(state, "plain.example")
        self.assertIn("seed_list", plain["provenance"])
        self.assertFalse(any(c["host"] == "127.0.0.1"
                             for c in state["candidates"]))
        self.assertEqual(summary["observations"]["seed_list"], 3)
        js = self.root / "seeds.json"
        js.write_text(json.dumps({"urls": ["https://json.example/api/"]}),
                      encoding="utf-8")
        state, _ = prospect.discover(
            self.root, NOW, settings=self.settings, seed_list_path=js)
        self.assertIn("seed_list",
                      self.card(state, "json.example")["provenance"])

    def test_priority_orders_but_never_excludes_platform(self):
        self._write_conditional({
            "docs.other.example": [
                "https://docs.other.example/guide/a",
                "https://docs.other.example/guide/b",
                "https://docs.other.example/guide/c"],
            "github.com": ["https://github.com/a/b"] * 3,
        })
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        docs = self.card(state, "docs.other.example")
        gh = self.card(state, "github.com")
        _s, reasons, _st = prospect._priority_components(gh)
        self.assertIn("deprioritized:platform_host", reasons)
        self.assertGreater(prospect._prospect_score(docs),
                           prospect._prospect_score(gh))
        # A big enough batch still reaches the platform host.
        sel = prospect.select_trial_batch(
            state, NOW, batch_size=50, settings=self.settings)
        self.assertIn("github.com", sel["selected"])
        top1 = prospect.select_trial_batch(
            state, NOW, batch_size=1, settings=self.settings)
        self.assertEqual(top1["selected"], ["docs.other.example"])
        self.assertIn("github.com", top1["deferred"])

    def test_batch_selector_skips_and_retries(self):
        self.frontier_good()
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        # second candidate host via observe + auto seed shape
        prospect.observe(state, "second.example", NOW, "seed_list",
                         seed_url="https://second.example/docs/")
        prospect._refresh_card_derived(
            self.card(state, "second.example"))
        now = NOW
        sel = prospect.select_trial_batch(state, now, batch_size=1,
                                          settings=self.settings)
        self.assertEqual(len(sel["selected"]), 1)
        self.assertEqual(len(sel["deferred"]), 1)
        # quarantined (unexpired) skipped; expired -> retry eligible
        cand = self.card(state, "good.example")
        cand["status"] = "quarantined"
        cand["quarantine"] = {"reason": "robots_disallowed",
                              "since": "2027-01-01T00:00:00Z",
                              "until": "2027-01-31T00:00:00Z"}
        sel = prospect.select_trial_batch(state, now, batch_size=5,
                                          settings=self.settings)
        self.assertNotIn("good.example", sel["selected"])
        self.assertIn("good.example",
                      [s["host"] for s in sel["skipped"]])
        later = NOW + timedelta(days=31)
        sel = prospect.select_trial_batch(state, later, batch_size=5,
                                          settings=self.settings)
        self.assertIn("good.example", sel["selected"])
        # qualifying trial awaits promotion -> skipped; expired -> retry
        cand["status"] = "trial"
        cand["quarantine"] = None
        cand["trial"] = {"decision": "qualify",
                         "expires_at": "2027-01-15T00:00:00Z", "score": 0.9}
        sel = prospect.select_trial_batch(state, NOW, batch_size=5,
                                          settings=self.settings)
        self.assertNotIn("good.example", sel["selected"])
        sel = prospect.select_trial_batch(
            state, NOW + timedelta(days=20), batch_size=5,
            settings=self.settings)
        self.assertIn("good.example", sel["selected"])
        # cooldown / paused hosts skipped (never forced)
        hosts_state = {
            "second.example": {"health": {
                "paused": False,
                "cooldown_until": "2027-01-10T00:00:00Z"}},
            "good.example": {"health": {"paused": True,
                                        "cooldown_until": None}},
        }
        sel = prospect.select_trial_batch(
            state, NOW, batch_size=5, hosts_state=hosts_state,
            settings=self.settings)
        self.assertEqual(sel["selected"], [])
        reasons = {s["host"]: s["reasons"] for s in sel["skipped"]}
        self.assertIn("host_cooldown", reasons["second.example"])
        self.assertIn("host_paused", reasons["good.example"])

    def test_unseeded_outbound_card_reported_no_seed(self):
        card = prospect._new_card("bare.example", "2027-01-01T00:00:00Z")
        card["inlinks"] = [{"origin_url": "https://docs.example/3/",
                            "target_url": "https://bare.example/x",
                            "source_id": "example"}]
        card["discovered_urls"] = []
        state = {"schema_version": 1, "candidates": [card]}
        sel = prospect.select_trial_batch(state, NOW, batch_size=5,
                                          settings=self.settings)
        self.assertEqual(sel["selected"], [])
        self.assertIn("no_seed", sel["skipped"][0]["reasons"])

    def test_trial_cli_batch_and_max_seconds(self):
        import contextlib
        import io
        self.write_frontiers([
            {"name": "Good", "url": "https://good.example/docs/",
             "path_prefixes": ["/docs/"]},
            {"name": "Second", "url": "https://second.example/docs/",
             "path_prefixes": ["/docs/"]},
        ])
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        prospect.save_state(self.root, state, NOW)
        pages = {}
        pages.update(good_site("good.example"))
        pages.update(good_site("second.example"))
        fetcher = fast(FakeFetcher(pages))
        orig_fetcher, orig_fp = prospect._default_fetcher, \
            prospect.load_index_fingerprints
        prospect._default_fetcher = lambda _s: fetcher
        prospect.load_index_fingerprints = lambda _r: {
            "page_hashes": set(), "simhashes": set()}
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = prospect.main(
                    ["--root", str(self.root), "trial",
                     "--all-eligible", "--batch", "1", "--now",
                     "2027-01-01T00:00:00Z"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload["trials"]), 1)
            self.assertEqual(len(payload["batch"]["deferred"]), 1)
            state2 = prospect.load_state(self.root)
            trialed = [c for c in state2["candidates"]
                       if c["status"] == "trial"]
            self.assertEqual(len(trialed), 1)
            # --max-seconds 0 defers everything, changes nothing trialed
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = prospect.main(
                    ["--root", str(self.root), "trial",
                     "--all-eligible", "--batch", "5", "--max-seconds", "0",
                     "--now", "2027-01-01T00:00:00Z"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["trials"], [])
            self.assertEqual(len(payload["batch"]["deferred"]), 1)
        finally:
            prospect._default_fetcher = orig_fetcher
            prospect.load_index_fingerprints = orig_fp

    def test_deterministic_repeated_discover_with_outbound(self):
        self._write_conditional({
            "docs.other.example": [
                "https://docs.other.example/guide/a",
                "https://docs.other.example/guide/b"]})
        state, _ = prospect.discover(self.root, NOW, settings=self.settings)
        prospect.save_state(self.root, state, NOW)
        first = (self.root / "_state" / "candidates.json").read_bytes()
        state2, _ = prospect.discover(self.root, NOW, settings=self.settings)
        prospect.save_state(self.root, state2, NOW)
        second = (self.root / "_state" / "candidates.json").read_bytes()
        self.assertEqual(first, second)


class TestValidateIntegration(ProspectCase):
    def test_crawler_validate_flags_bad_candidates(self):
        state, _ = self.discover_good()
        prospect.save_state(self.root, state, NOW)
        errors, _warnings = crawler.validate(self.root)
        self.assertFalse([e for e in errors if "candidates.json" in e], errors)
        # inject a prohibited field -> gate must fire
        bad = copy.deepcopy(state)
        bad["candidates"][0]["snippet"] = "must not be here"
        state_path = self.root / "_state" / "candidates.json"
        state_path.write_text(json.dumps(bad), encoding="utf-8")
        errors, _warnings = crawler.validate(self.root)
        self.assertTrue(any("candidates.json" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
