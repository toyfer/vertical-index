#!/usr/bin/env python3
"""Stdlib unittest suite for vertical-index PoC (no network)."""
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import crawler
from extract import contains_pii, extract, make_snippet, redact_pii
from robots9309 import Robots9309
from urlnorm import display_url, normalize_url, page_key


def sample_cfg():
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
        "rate_limit": {"delay_seconds": 0, "timeout_seconds": 18},
    }


class FakeFetcher:
    def __init__(self, pages, robots_text="User-agent: *\nDisallow: /3/private/\n",
                 robots_status=200, robots_headers=None):
        self.pages = pages  # url -> (status, body, headers) or FetchResult
        self.robots_text = robots_text
        self.robots_status = robots_status
        self.robots_headers = robots_headers or {}
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        if url.endswith("/robots.txt"):
            headers = {"content-type": "text/plain"}
            headers.update(self.robots_headers)
            return crawler.FetchResult(
                status=self.robots_status, final_url=url,
                headers=headers,
                body=(self.robots_text or "").encode())
        page = self.pages.get(url)
        if page is None:
            return crawler.FetchResult(status=404, final_url=url, body=b"not found")
        if isinstance(page, crawler.FetchResult):
            return page
        status, body, headers = page
        return crawler.FetchResult(status=status, final_url=url, headers=headers,
                                   body=body.encode() if isinstance(body, str) else body)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.t += timedelta(seconds=1)
        return self.t


def html_page(title, body_inner, meta_desc=None, robots_meta=None, canonical=None):
    meta = ""
    if meta_desc:
        meta += '<meta name="description" content="%s">' % meta_desc
    if robots_meta:
        meta += '<meta name="robots" content="%s">' % robots_meta
    link = '<link rel="canonical" href="%s">' % canonical if canonical else ""
    return ("<html><head><title>%s</title>%s%s</head><body>%s</body></html>"
            % (title, meta, link, body_inner))


class TestUrlNorm(unittest.TestCase):
    CASES = [
        (" HTTP://Example.COM:80/a//b/../c/ ", "http://example.com/a/c"),
        ("https://www.example.com:443/x/", "https://example.com/x"),
        ("https://example.com/%7euser", "https://example.com/~user"),
        ("https://example.com/a%2fb", "https://example.com/a%2Fb"),
        ("https://example.com/p?utm_source=x&b=2&a=1", "https://example.com/p?a=1&b=2"),
        ("https://example.com/p#sec", "https://example.com/p"),
        ("https://example.com/p?b&a=", "https://example.com/p?a=&b="),
        ("https://example.com/a/./b/../c", "https://example.com/a/c"),
        ("https://www2.example.com/", "https://www2.example.com/"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
        ("https://example.com./x", "https://example.com/x"),
        ("https://user:pass@example.com/x", "https://example.com/x"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/p?fbclid=zzz&lang=en", "https://example.com/p?lang=en"),
    ]

    def test_golden(self):
        for raw, expected in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_url(raw), expected)

    def test_idempotent(self):
        for raw, _ in self.CASES:
            once = normalize_url(raw)
            self.assertEqual(normalize_url(once), once, raw)

    def test_display_preserves_www_but_key_strips(self):
        u = "https://www.example.com/x/"
        self.assertEqual(display_url(u), "https://www.example.com/x")
        self.assertEqual(page_key(u), "https://example.com/x")


class TestRobots(unittest.TestCase):
    TEXT = ("User-agent: *\nDisallow: /admin/\nAllow: /admin/public\n"
            "Crawl-delay: 2\n\n"
            "User-agent: vertical-index-crawler\nDisallow: /only-us/\n")

    def test_specific_group_replaces_star(self):
        p = Robots9309.parse(self.TEXT)
        self.assertFalse(p.can_fetch("vertical-index-crawler", "https://x/only-us/a"))
        self.assertTrue(p.can_fetch("vertical-index-crawler", "https://x/admin/a"))
        self.assertFalse(p.can_fetch("otherbot", "https://x/admin/a"))
        self.assertTrue(p.can_fetch("otherbot", "https://x/admin/public/page"))

    def test_crawl_delay(self):
        p = Robots9309.parse(self.TEXT)
        self.assertEqual(p.crawl_delay("otherbot"), 2.0)

    def test_question_mark_literal(self):
        p = Robots9309.parse("User-agent: *\nDisallow: /TR/?\n")
        self.assertTrue(p.can_fetch("*", "https://www.w3.org/TR/webauthn-3/"))
        self.assertFalse(p.can_fetch("*", "https://www.w3.org/TR/?x=1"))

    def test_robots_fetch_fail_closed_503(self):
        f = FakeFetcher({}, robots_status=503)
        info = crawler.fetch_robots("https://docs.example/", f)
        self.assertFalse(info["available"])
        self.assertEqual(info["policy"], "unavailable")

    def test_robots_fetch_404_allow_all(self):
        f = FakeFetcher({}, robots_status=404)
        info = crawler.fetch_robots("https://docs.example/", f)
        self.assertTrue(info["available"])

    def test_robots_fetch_html_unparseable(self):
        f = FakeFetcher({}, robots_text="<html><body>nope</body></html>")
        info = crawler.fetch_robots("https://docs.example/", f)
        self.assertFalse(info["available"])


class TestExtract(unittest.TestCase):
    def test_heading_paths_and_anchor(self):
        doc = extract(html_page("My Page",
            '<h1 id="top">Top</h1><p>intro text here for testing purposes ok</p>'
            '<h2 id="sub">Sub</h2><p>sub text here for testing purposes ok</p>'
            '<h3>Deep</h3><p>deep text</p><h2>Second</h2><p>second text</p>'),
            "https://docs.example/3/a.html")
        paths = [s.heading_path for s in doc["sections"]]
        self.assertEqual(paths, [["Top"], ["Top", "Sub"], ["Top", "Sub", "Deep"],
                                 ["Top", "Second"]])
        self.assertEqual(doc["sections"][1].anchor, "sub")
        self.assertFalse(doc["noheadings_fallback"])

    def test_no_heading_fallback(self):
        doc = extract(html_page("Plain Title", "<p>only body text here ok fine</p>"),
                      "https://docs.example/3/plain.html")
        self.assertTrue(doc["noheadings_fallback"])
        self.assertEqual(len(doc["sections"]), 1)
        self.assertEqual(doc["sections"][0].heading, "Plain Title")
        self.assertEqual(doc["sections"][0].heading_path, ["Plain Title"])

    def test_no_heading_no_title_fallback(self):
        doc = extract("<html><body><p>body only text here ok</p></body></html>",
                      "https://docs.example/3/some-page.html")
        self.assertEqual(doc["title"], "some-page")
        self.assertEqual(doc["sections"][0].heading_path, ["some-page"])

    def test_snippet_bounds_and_sentence_cut(self):
        jp = "あ" * 120 + "。" + "い" * 200
        s = make_snippet(jp)
        self.assertLessEqual(len(s), 240)
        self.assertTrue(s.endswith("。"))
        en = "word " * 200
        self.assertLessEqual(len(make_snippet(en)), 240)

    def test_meta_description_first_section(self):
        cfg = sample_cfg()
        doc = extract(html_page("T", "<h1>H</h1><p>body paragraph text here ok</p>",
                                meta_desc="Meta description wins here."),
                      "https://docs.example/3/a.html")
        recs = crawler.build_records(cfg, doc, "https://docs.example/3/a.html",
                                     "https://docs.example/3/a.html",
                                     "2026-12-31T00:00:00Z", 200, "text/html", None)
        self.assertEqual(recs[0]["snippet"], "Meta description wins here.")
        self.assertEqual(recs[0]["snippet_strategy"], "meta_description")

    def test_sidebar_skipped_and_permalink_stripped(self):
        doc = extract(html_page("T",
            '<div class="sphinxsidebar"><h3>Previous topic</h3><p>nav junk text</p></div>'
            '<h1>Real Heading ¶</h1><p>real body text here ok fine</p>'),
            "https://docs.example/3/a.html")
        self.assertEqual([s.heading for s in doc["sections"]], ["Real Heading"])

    def test_deterministic_id_vector(self):
        expected = hashlib.sha256(
            "example\0https://docs.example/3/a.html\0Top\0Sub".encode()) \
            .hexdigest()[:16]
        got = crawler.make_record_id("example", "https://docs.example/3/a.html",
                                     ["Top", "Sub"])
        self.assertEqual(got, expected)
        self.assertNotEqual(got, crawler.make_record_id(
            "example", "https://docs.example/3/a.html", ["Top", "Other"]))


def fake_web():
    return {
        "https://docs.example/3": (200, html_page("Home",
            '<h1>Home</h1><p>Welcome to the example docs home page text.</p>'
            '<a href="/3/a.html">A</a><a href="/3/b.html">B</a>'
            '<a href="https://external.example/x">ext</a>'
            '<a href="/3/private/secret">priv</a>'
            '<a href="/3/missing">missing</a>'
            '<a href="/3/noindex.html">noindex</a>'), {"content-type": "text/html"}),
        "https://docs.example/3/a.html": (200, html_page("Page A",
            '<h1>Alpha</h1><p>Alpha section discusses asyncio tasks in detail here.</p>'
            '<h2>Beta</h2><p>Beta subsection text is here for searching.</p>'),
            {"content-type": "text/html"}),
        "https://docs.example/3/b.html": (200, html_page("Page B",
            "<p>日本語の通知に関する本文テキストですこれはテストです。</p>"),
            {"content-type": "text/html; charset=utf-8"}),
        "https://docs.example/3/noindex.html": (200, html_page("Hidden",
            "<h1>Hidden</h1><p>secret index text</p>", robots_meta="noindex"),
            {"content-type": "text/html"}),
    }


class TestCrawlFake(unittest.TestCase):
    def run_crawl(self, pages=None, robots_status=200, limit=None, **kw):
        fetcher = FakeFetcher(pages or fake_web(), robots_status=robots_status)
        return crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock(),
                                    limit_pages=limit, **kw), fetcher

    def test_accounting_invariant_and_reasons(self):
        result, _ = self.run_crawl()
        c = result["counts"]
        self.assertEqual(c["fetched"], 3)
        self.assertEqual(c["fetched"] + c["skipped"] + c["failed"],
                         result["accounted"])
        self.assertEqual(result["accounted"], 7)  # home,a,b,ext,priv,missing,noindex
        self.assertEqual(result["skipped_counter"].get("allowlist_out"), 1)
        self.assertEqual(result["skipped_counter"].get("robots_disallowed"), 1)
        self.assertEqual(result["skipped_counter"].get("noindex"), 1)
        self.assertEqual(result["failed_counter"].get("http_404"), 1)
        urls = {r["url"] for r in result["records"]}
        self.assertNotIn("https://docs.example/3/noindex.html", urls)

    def test_records_shape_no_prohibited(self):
        result, _ = self.run_crawl()
        for r in result["records"]:
            self.assertEqual(list(r.keys()), crawler.RECORD_FIELDS)
            self.assertLessEqual(len(r["snippet"]), 240)
            self.assertEqual(r["snippet_chars"], len(r["snippet"]))
            self.assertLessEqual(len(crawler.record_line(r).encode()), 4096)
            self.assertTrue(r["robots_allowed"])
            self.assertFalse(r["noindex"] or r["noarchive"])
        # no-heading page B: single record heading == title
        b = [r for r in result["records"] if "/b.html" in r["canonical_url"]]
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["heading"], "Page B")
        self.assertEqual(b[0]["heading_path"], ["Page B"])

    def test_robots_unavailable_fetches_nothing(self):
        result, fetcher = self.run_crawl(robots_status=503)
        self.assertEqual(result["counts"]["fetched"], 0)
        self.assertEqual(result["skipped_counter"].get("robots_unavailable"), 1)
        self.assertEqual(result["records"], [])
        self.assertEqual(result["requests"], 1)  # robots only

    def test_max_pages_exceeded_counted(self):
        result, _ = self.run_crawl(limit=1)
        self.assertEqual(result["counts"]["fetched"], 1)
        self.assertGreaterEqual(
            result["skipped_counter"].get("max_pages_exceeded", 0), 1)
        total = result["counts"]["fetched"] + result["counts"]["skipped"] \
            + result["counts"]["failed"]
        self.assertEqual(total, result["accounted"])

    def test_captcha_stops_host(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/cap.html">cap</a><a href="/3/a.html">A</a>'),
                {"content-type": "text/html"}),
            "https://docs.example/3/cap.html": (200,
                "<html><body>cf-challenge verify you are human</body></html>",
                {"content-type": "text/html"}),
            "https://docs.example/3/a.html": (200, html_page("A", "<h1>A</h1><p>x text</p>"),
                                              {"content-type": "text/html"}),
        }
        result, _ = self.run_crawl(pages=pages)
        self.assertEqual(result["failed_counter"].get("captcha_challenge"), 1)
        self.assertEqual(result["skipped_counter"].get("host_stopped"), 1)

    def test_relative_links_resolve_against_raw_final_url(self):
        # Server redirects /3/dir -> /3/dir/ ; relative hrefs must resolve
        # against the raw final URL, not the slash-stripped display form.
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p><a href="/3/dir/">dir</a>'),
                {"content-type": "text/html"}),
            "https://docs.example/3/dir": crawler.FetchResult(
                status=200, final_url="https://docs.example/3/dir/",
                headers={"content-type": "text/html"},
                body=html_page("Dir",
                    '<h1>Dir</h1><p>dir text here ok</p>'
                    '<a href="next.html">next</a>').encode()),
            "https://docs.example/3/dir/next.html": (200, html_page("Next",
                "<h1>Next</h1><p>next text here ok</p>"),
                {"content-type": "text/html"}),
        }
        result, _ = self.run_crawl(pages=pages)
        self.assertEqual(result["counts"]["fetched"], 3)
        urls = {r["canonical_url"] for r in result["records"]}
        self.assertIn("https://docs.example/3/dir/next.html", urls)

    def test_http_403_stops_host(self):
        pages = {
            "https://docs.example/3": (403, "forbidden", {"content-type": "text/html"}),
        }
        result, _ = self.run_crawl(pages=pages)
        self.assertEqual(result["failed_counter"].get("http_403"), 1)
        self.assertTrue(result["stop_reasons"])

    def test_canonical_external_ignored_internal_used(self):
        cfg = sample_cfg()
        doc = extract(html_page("T", "<h1>H</h1><p>text here ok fine</p>",
                                canonical="https://external.example/elsewhere"),
                      "https://docs.example/3/a.html")
        recs = crawler.build_records(cfg, doc, "https://docs.example/3/a.html",
                                     "https://docs.example/3/a.html",
                                     "2026-12-31T00:00:00Z", 200, "text/html", None)
        self.assertEqual(recs[0]["canonical_url"], "https://docs.example/3/a.html")

    def test_incremental_unchanged_byte_identical(self):
        r1, _ = self.run_crawl()
        merged1, _ = crawler.merge_records([], r1["records"])
        clock2 = Clock()
        clock2.t += timedelta(days=1)
        fetcher2 = FakeFetcher(fake_web())
        r2 = crawler.crawl_source(sample_cfg(), fetcher2, now_fn=clock2)
        merged2, diff = crawler.merge_records(merged1, r2["records"])
        self.assertEqual(crawler.serialize_records(merged1),
                         crawler.serialize_records(merged2))
        self.assertEqual(diff["added"], 0)
        self.assertEqual(diff["changed"], 0)
        # change page A only
        pages = fake_web()
        pages["https://docs.example/3/a.html"] = (200, html_page("Page A",
            '<h1>Alpha</h1><p>COMPLETELY NEW alpha text about zebras here ok.</p>'
            '<h2>Beta</h2><p>Beta subsection text is here for searching.</p>'),
            {"content-type": "text/html"})
        fetcher3 = FakeFetcher(pages)
        r3 = crawler.crawl_source(sample_cfg(), fetcher3, now_fn=Clock())
        merged3, diff3 = crawler.merge_records(merged2, r3["records"])
        self.assertEqual(diff3["changed"], 1)  # Alpha section only
        b_before = [r for r in merged2 if "/b.html" in r["canonical_url"]]
        b_after = [r for r in merged3 if "/b.html" in r["canonical_url"]]
        self.assertEqual(crawler.serialize_records(b_before),
                         crawler.serialize_records(b_after))

    def test_deterministic_serialization_and_gzip(self):
        result, _ = self.run_crawl()
        raw1 = crawler.serialize_records(result["records"])
        raw2 = crawler.serialize_records(list(reversed(result["records"])))
        self.assertEqual(raw1, raw2)
        gz1, gz2 = crawler.gzip_bytes(raw1), crawler.gzip_bytes(raw1)
        self.assertEqual(gz1, gz2)
        self.assertEqual(gz1[4:8], b"\x00\x00\x00\x00")  # mtime=0


class TestSearchAndRemovals(unittest.TestCase):
    def test_search_fts_and_jp_fallback(self):
        fetcher = FakeFetcher(fake_web())
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock())
        hits = crawler.search_records(result["records"], "asyncio", limit=5)
        self.assertTrue(hits)
        self.assertTrue(any("/a.html" in h["url"] for h in hits))
        self.assertEqual(hits[0]["heading_path"][0], "Alpha")
        jp = crawler.search_records(result["records"], "通知", limit=5)
        self.assertTrue(jp)
        self.assertTrue(any("/b.html" in h["url"] for h in jp))

    def test_removals_match(self):
        self.assertTrue(crawler.matches_removals(
            "https://docs.example/3/a.html", ["https://docs.example/3/a.html"]))
        self.assertFalse(crawler.matches_removals(
            "https://docs.example/3/b.html", ["https://docs.example/3/a.html"]))

    def test_secret_and_prohibited_detection(self):
        cfg = sample_cfg()
        r = {
            "id": "0" * 16, "url": "https://docs.example/3/a.html",
            "canonical_url": "https://docs.example/3/a.html", "title": "T",
            "heading": "H", "heading_path": ["H"], "snippet": "s",
            "lang": "en", "source": "example", "version": "current",
            "fetched_at": "2026-12-31T00:00:00Z", "content_type": "text/html",
            "status": 200, "license": cfg["license"], "robots_allowed": True,
            "noindex": False, "noarchive": False, "hash": "0" * 64,
            "page_hash": "0" * 64, "lastmod": None, "snippet_chars": 1,
            "snippet_strategy": "lead", "schema_version": 1,
            "body": "full text must never be stored",
        }
        errs = crawler.validate_record(r, cfg, {"docs.example"}, [])
        self.assertTrue(any("prohibited" in e or "unknown" in e for e in errs))
        fake_secret = "ghp_" + "A" * 36
        self.assertTrue(any(p.search(fake_secret) for p in crawler.SECRET_PATTERNS))
        # legit documentation mentions of tags are fine; markup residue is not
        ok_rec = dict(r)
        ok_rec.pop("body")
        ok_rec["id"] = crawler.make_record_id("example", ok_rec["canonical_url"], ["H"])
        ok_rec["snippet"] = "add a <link> element to the <head>"
        ok_rec["snippet_chars"] = len(ok_rec["snippet"])
        self.assertFalse(any("HTML tag" in e for e in
                             crawler.validate_record(ok_rec, cfg, {"docs.example"}, [])))
        bad_rec = dict(ok_rec)
        bad_rec["snippet"] = '<div class="x">hello</div>'
        bad_rec["snippet_chars"] = len(bad_rec["snippet"])
        self.assertTrue(any("HTML tag" in e for e in
                            crawler.validate_record(bad_rec, cfg, {"docs.example"}, [])))


class TestHostsStateAndValidator(unittest.TestCase):
    def test_failure_preserves_fingerprint_and_sets_cooldown(self):
        state = {"schema_version": 1, "updated_at": None, "hosts": {
            "docs.example": {"fingerprints": {"robots_sha256": "abc"},
                             "robots": {}, "health": {"consecutive_failures": 0}}}}
        at = datetime(2026, 12, 31, tzinfo=timezone.utc)
        result = {"robots": {"docs.example": {"available": False,
                                              "http_status": 503,
                                              "sha256": "zzz",
                                              "policy": "unavailable"}},
                  "stopped": {}, "fingerprints": {}}
        crawler.update_hosts_state(state, sample_cfg(), result, at)
        entry = state["hosts"]["docs.example"]
        self.assertEqual(entry["fingerprints"]["robots_sha256"], "abc")
        self.assertEqual(entry["health"]["consecutive_failures"], 1)
        self.assertIsNotNone(entry["health"]["cooldown_until"])
        # second failure -> paused
        crawler.update_hosts_state(state, sample_cfg(), result, at)
        self.assertTrue(state["hosts"]["docs.example"]["health"]["paused"])

    def test_validate_roundtrip_temp_repo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = sample_cfg()
            (root / "config").mkdir()
            (root / "sources" / "example").mkdir(parents=True)
            (root / "schema").mkdir()
            (root / "_state").mkdir()
            allow = {"schema_version": 1, "distribution": {"base_url": "https://example/"}, "sources": [cfg]}
            crawler.write_json(root / "config" / "allowlist.json", allow)
            crawler.write_json(root / "removals.json", {"schema_version": 1, "removals": []})
            crawler.write_json(root / "_state" / "hosts.json",
                               {"schema_version": 1, "updated_at": None, "hosts": {}})
            fetcher = FakeFetcher(fake_web())
            result = crawler.crawl_source(cfg, fetcher, now_fn=Clock())
            merged, diff = crawler.merge_records([], result["records"])
            files, stats = crawler.write_shards(root, "example", "current", merged)
            man = crawler.build_manifest(cfg, files, stats,
                                         {"fetched_from": result["fetched_from"],
                                          "fetched_to": result["fetched_to"],
                                          "requests": result["requests"]},
                                         diff, result["counts"],
                                         result["skipped_counter"],
                                         result["failed_counter"],
                                         result["skipped_items"],
                                         result["failed_items"],
                                         result["stop_reasons"], 0,
                                         "2026-12-31T00:00:00Z",
                                         "2026-12-31T00:00:00Z", None,
                                         result["noheadings_fallback"])
            crawler.write_source_json(root, cfg)
            crawler.write_json(root / "sources" / "example" / "manifest.json", man)
            crawler.write_catalog(root, allow)
            errors, _warnings = crawler.validate(root)
            self.assertEqual(errors, [])
            # schema files are valid JSON
            for name in ("index-record.schema.json", "catalog.schema.json",
                         "manifest.schema.json"):
                src = Path(__file__).parent.parent / "schema" / name
                json.loads(src.read_text())


def _bare_gate_record(i):
    return {"id": "%016x" % i,
            "url": "https://docs.example/3/p%d.html" % i,
            "canonical_url": "https://docs.example/3/p%d.html" % i,
            "heading": "H%d" % i}


class TestRetentionAndGate(unittest.TestCase):
    def _full_merged(self):
        fetcher = FakeFetcher(fake_web())
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock())
        merged, _ = crawler.merge_records([], result["records"])
        return merged

    def test_limit1_does_not_shrink(self):
        merged1 = self._full_merged()
        fetcher = FakeFetcher(fake_web())
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock(),
                                      limit_pages=1)
        self.assertEqual(result["counts"]["fetched"], 1)
        combined, info, _pending = crawler.apply_retention(merged1, result)
        merged2, _diff = crawler.merge_records(merged1, combined)
        self.assertEqual({r["canonical_url"] for r in merged2},
                         {r["canonical_url"] for r in merged1})
        self.assertGreaterEqual(
            info["retained_transient_pages"] + info["retained_not_attempted_pages"], 2)
        self.assertEqual(info["removed_policy_pages"], 0)

    def test_403_midway_retains(self):
        merged1 = self._full_merged()
        pages = fake_web()
        pages["https://docs.example/3/a.html"] = (
            403, "forbidden", {"content-type": "text/html"})
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        combined, info, _pending = crawler.apply_retention(merged1, result)
        canonicals = {r["canonical_url"] for r in combined}
        self.assertIn("https://docs.example/3/a.html", canonicals)
        self.assertIn("https://docs.example/3/b.html", canonicals)
        self.assertGreater(info["retained_transient_sections"], 0)
        # Retained safely: the shrink gate passes (no destructive loss).
        merged2, _ = crawler.merge_records(merged1, combined)
        self.assertEqual(crawler.evaluate_shrink_gate(
            merged1, merged2, result, info), [])

    def test_policy_noindex_removes(self):
        merged1 = self._full_merged()
        pages = fake_web()
        pages["https://docs.example/3/a.html"] = (200, html_page(
            "Page A", "<h1>Alpha</h1><p>alpha text here ok fine</p>",
            robots_meta="noindex"), {"content-type": "text/html"})
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        combined, info, _pending = crawler.apply_retention(merged1, result)
        self.assertNotIn("https://docs.example/3/a.html",
                         {r["canonical_url"] for r in combined})
        self.assertGreaterEqual(info["removed_policy_pages"], 1)

    def test_removals_and_404_remove(self):
        merged1 = self._full_merged()
        result = crawler.crawl_source(
            sample_cfg(), FakeFetcher(fake_web()), now_fn=Clock(),
            removals=["https://docs.example/3/a.html"])
        combined, info, _pending = crawler.apply_retention(merged1, result)
        self.assertNotIn("https://docs.example/3/a.html",
                         {r["canonical_url"] for r in combined})
        self.assertGreaterEqual(info["removed_policy_pages"], 1)
        pages = fake_web()
        pages["https://docs.example/3/a.html"] = (
            404, "gone", {"content-type": "text/html"})
        result2 = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                       now_fn=Clock())
        # Two-strike: the first 404 retains prior records (pending
        # strike); a second consecutive 404 encounter removes them.
        combined2, info2, pending2 = crawler.apply_retention(merged1, result2)
        self.assertIn("https://docs.example/3/a.html",
                      {r["canonical_url"] for r in combined2})
        self.assertEqual(info2["removed_gone_pages"], 0)
        self.assertGreaterEqual(info2["retained_pending_gone_pages"], 1)
        self.assertEqual(info2["pending_gone_pages"], 1)
        self.assertEqual(len(pending2), 1)
        combined3, info3, pending3 = crawler.apply_retention(
            merged1, result2, pending_gone=pending2)
        self.assertNotIn("https://docs.example/3/a.html",
                         {r["canonical_url"] for r in combined3})
        self.assertGreaterEqual(info3["removed_gone_pages"], 1)
        self.assertEqual(pending3, {})

    def test_shrink_gate_triggers(self):
        existing = [_bare_gate_record(i) for i in range(20)]
        errs = crawler.evaluate_shrink_gate(
            existing, [], {"counts": {"fetched": 0, "failed": 3}},
            {"removed_policy_sections": 0, "removed_gone_sections": 0})
        self.assertTrue(any("fetched=0" in e for e in errs))
        self.assertTrue(any("record drop" in e for e in errs))
        # >30% record drop even with some fetches
        errs = crawler.evaluate_shrink_gate(
            existing, existing[:10], {"counts": {"fetched": 5, "failed": 0}},
            {"partial": True})
        self.assertTrue(any("record drop" in e for e in errs))
        # failure-rate spike
        errs = crawler.evaluate_shrink_gate(
            existing, existing, {"counts": {"fetched": 1, "failed": 9}},
            {"partial": True})
        self.assertTrue(any("failure-rate" in e for e in errs))
        # below per-source min threshold (not partial)
        errs = crawler.evaluate_shrink_gate(
            existing, existing, {"counts": {"fetched": 1, "failed": 0}}, {})
        self.assertTrue(any("min threshold" in e for e in errs))
        # explicit partial crawl with low fetched passes the min gate
        errs = crawler.evaluate_shrink_gate(
            existing, existing, {"counts": {"fetched": 1, "failed": 0}},
            {"partial": True})
        self.assertEqual(errs, [])

    def _build_temp_repo(self, root):
        cfg = sample_cfg()
        (root / "config").mkdir(parents=True)
        (root / "sources" / "example").mkdir(parents=True)
        (root / "schema").mkdir()
        (root / "_state").mkdir()
        allow = {"schema_version": 1,
                 "distribution": {"base_url": "https://example/"},
                 "sources": [cfg]}
        crawler.write_json(root / "config" / "allowlist.json", allow)
        crawler.write_json(root / "removals.json",
                           {"schema_version": 1, "removals": []})
        crawler.write_json(root / "_state" / "hosts.json",
                           {"schema_version": 1, "updated_at": None, "hosts": {}})
        result = crawler.crawl_source(cfg, FakeFetcher(fake_web()),
                                      now_fn=Clock())
        merged, diff = crawler.merge_records([], result["records"])
        files, stats = crawler.write_shards(root, "example", "current", merged)
        man = crawler.build_manifest(
            cfg, files, stats,
            {"fetched_from": result["fetched_from"],
             "fetched_to": result["fetched_to"],
             "requests": result["requests"]},
            diff, result["counts"], result["skipped_counter"],
            result["failed_counter"], result["skipped_items"],
            result["failed_items"], result["stop_reasons"], 0,
            "2026-12-31T00:00:00Z", "2026-12-31T00:00:00Z", None,
            result["noheadings_fallback"])
        crawler.write_source_json(root, cfg)
        crawler.write_json(root / "sources" / "example" / "manifest.json", man)
        crawler.write_catalog(root, allow)
        return cfg

    def test_cmd_crawl_limit_pages_never_shrinks_and_gate_persists_health(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_temp_repo(root)
            before = crawler.load_existing_records(root, "example")
            before_canonicals = {r["canonical_url"] for r in before}
            orig = crawler.RealFetcher
            try:
                crawler.RealFetcher = lambda **kw: FakeFetcher(fake_web())
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = crawler.main(["--root", str(root), "crawl",
                                       "--limit-pages", "1"])
            finally:
                crawler.RealFetcher = orig
            self.assertEqual(rc, 0)
            after = crawler.load_existing_records(root, "example")
            self.assertEqual({r["canonical_url"] for r in after},
                             before_canonicals)
            # All-fail crawl: gate fails, shards untouched, host
            # health (cooldown) still persisted to _state/hosts.json.
            shard = root / "sources" / "example" / "versions" / "current" / "docs.jsonl.gz"
            shard_bytes_before = shard.read_bytes()
            crawler.write_json(root / "_state" / "hosts.json",
                               {"schema_version": 1, "updated_at": None, "hosts": {}})
            try:
                crawler.RealFetcher = lambda **kw: FakeFetcher(
                    fake_web(), robots_status=503)
                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = crawler.main(["--root", str(root), "crawl"])
            finally:
                crawler.RealFetcher = orig
            self.assertNotEqual(rc2, 0)
            self.assertEqual(shard.read_bytes(), shard_bytes_before)
            hosts = crawler.read_json(root / "_state" / "hosts.json")
            health = hosts["hosts"]["docs.example"]["health"]
            self.assertGreaterEqual(health["consecutive_failures"], 1)
            self.assertIsNotNone(health["cooldown_until"])


class TestRobotsHardening(unittest.TestCase):
    def test_robots_max_size_fail_closed(self):
        f = FakeFetcher({}, robots_text="User-agent: *\n" + "#" * 600000)
        info = crawler.fetch_robots("https://docs.example/", f)
        self.assertFalse(info["available"])

    def test_robots_cache_control_ttl(self):
        f = FakeFetcher({}, robots_headers={"cache-control": "max-age=3600"})
        info = crawler.fetch_robots("https://docs.example/", f)
        self.assertEqual(info["ttl_seconds"], 3600)
        f2 = FakeFetcher({}, robots_headers={"cache-control": "max-age=999999"})
        info2 = crawler.fetch_robots("https://docs.example/", f2)
        self.assertEqual(info2["ttl_seconds"], 86400)

    def test_robots_manual_redirects(self):
        class DictFetcher:
            def __init__(self, pages):
                self.pages = pages
                self.fetched = []

            def fetch(self, url):
                self.fetched.append(url)
                return self.pages.get(
                    url, crawler.FetchResult(status=404, final_url=url, body=b""))

        ok_pages = {
            "https://docs.example/robots.txt": crawler.FetchResult(
                status=301, final_url="https://docs.example/robots.txt",
                headers={"location": "/robots2.txt"}, body=b""),
            "https://docs.example/robots2.txt": crawler.FetchResult(
                status=200, final_url="https://docs.example/robots2.txt",
                headers={"content-type": "text/plain"},
                body=b"User-agent: *\nDisallow: /x/\n"),
        }
        info = crawler.fetch_robots("https://docs.example/", DictFetcher(ok_pages))
        self.assertTrue(info["available"])
        self.assertEqual(info["requests_made"], 2)
        self.assertFalse(info["parser"].can_fetch("*", "https://docs.example/x/a"))
        cross = {
            "https://docs.example/robots.txt": crawler.FetchResult(
                status=302, final_url="https://docs.example/robots.txt",
                headers={"location": "https://evil.example/robots.txt"}, body=b""),
        }
        info2 = crawler.fetch_robots("https://docs.example/", DictFetcher(cross))
        self.assertFalse(info2["available"])
        loop = {
            "https://docs.example/robots.txt": crawler.FetchResult(
                status=301, final_url="https://docs.example/robots.txt",
                headers={"location": "/r2.txt"}, body=b""),
            "https://docs.example/r2.txt": crawler.FetchResult(
                status=301, final_url="https://docs.example/r2.txt",
                headers={"location": "/robots.txt"}, body=b""),
        }
        info3 = crawler.fetch_robots("https://docs.example/", DictFetcher(loop))
        self.assertFalse(info3["available"])

    def test_robots_cache_reuse_and_expiry(self):
        class OkFetcher:
            def fetch(self, url):
                return crawler.FetchResult(
                    status=200, final_url=url,
                    headers={"content-type": "text/plain"},
                    body=b"User-agent: *\nDisallow: /private/\n")

        class BadFetcher:
            def fetch(self, url):
                return crawler.FetchResult(status=503, final_url=url, body=b"")

        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        info1 = crawler.fetch_robots("https://docs.example/", OkFetcher(),
                                     now_dt=now)
        self.assertTrue(info1["available"])
        cached = {"fetched_at": info1["fetched_at"],
                  "ttl_seconds": info1["ttl_seconds"],
                  "expires_at": info1["expires_at"], "policy": "allowed",
                  "http_status": 200, "sha256": info1["sha256"],
                  "rules": info1["rules"]}
        info2 = crawler.fetch_robots("https://docs.example/", BadFetcher(),
                                     now_dt=now + timedelta(hours=1),
                                     cached=cached)
        self.assertTrue(info2["available"])
        self.assertTrue(info2["cached"])
        self.assertEqual(info2["requests_made"], 0)
        self.assertFalse(info2["parser"].can_fetch(
            "*", "https://docs.example/private/x"))
        info3 = crawler.fetch_robots("https://docs.example/", BadFetcher(),
                                     now_dt=now + timedelta(hours=25),
                                     cached=cached)
        self.assertFalse(info3["available"])
        self.assertGreaterEqual(info3["requests_made"], 1)

    def test_retry_after_parse(self):
        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        self.assertEqual(crawler.parse_retry_after("7200", now),
                         now + timedelta(seconds=7200))
        from email.utils import formatdate
        http_date = formatdate((now + timedelta(hours=3)).timestamp(), usegmt=True)
        self.assertEqual(crawler.parse_retry_after(http_date, now),
                         now + timedelta(hours=3))
        self.assertIsNone(crawler.parse_retry_after("garbage", now))

    def test_page_redirect_into_disallow_not_fetched(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/redir.html">R</a>'), {"content-type": "text/html"}),
            "https://docs.example/3/redir.html": crawler.FetchResult(
                status=301, final_url="https://docs.example/3/redir.html",
                headers={"location": "/3/private/secret"}, body=b""),
            "https://docs.example/3/private/secret": (200, html_page(
                "Secret", "<h1>Secret</h1><p>secret should never appear here</p>"),
                {"content-type": "text/html"}),
        }
        fetcher = FakeFetcher(pages)
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock())
        self.assertNotIn("https://docs.example/3/private/secret", fetcher.fetched)
        urls = {r["url"] for r in result["records"]}
        self.assertFalse(any("private" in u for u in urls))
        self.assertGreaterEqual(
            result["skipped_counter"].get("robots_disallowed", 0), 1)

    def test_redirect_trailing_slash_is_not_a_loop(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/dir">D</a>'), {"content-type": "text/html"}),
            "https://docs.example/3/dir": crawler.FetchResult(
                status=301, final_url="https://docs.example/3/dir",
                headers={"location": "/3/dir/"}, body=b""),
            "https://docs.example/3/dir/": (200, html_page("Dir",
                '<h1>DirPage</h1><p>dir page text here ok</p>'),
                {"content-type": "text/html"}),
        }
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        self.assertEqual(result["counts"]["fetched"], 2)

    def test_page_final_url_disallowed_not_stored(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/fake.html">F</a>'), {"content-type": "text/html"}),
            "https://docs.example/3/fake.html": crawler.FetchResult(
                status=200, final_url="https://docs.example/3/private/fake.html",
                headers={"content-type": "text/html"},
                body=html_page("Fake",
                    "<h1>Fake</h1><p>fake secret text should not be stored</p>").encode()),
        }
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        self.assertFalse(any("private" in r["url"] for r in result["records"]))
        self.assertGreaterEqual(
            result["skipped_counter"].get("robots_disallowed", 0), 1)

    def test_x_robots_none_and_meta_none(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/x.html">X</a><a href="/3/y.html">Y</a>'),
                {"content-type": "text/html"}),
            "https://docs.example/3/x.html": (200, html_page(
                "X", "<h1>Xray</h1><p>xray text should not be indexed here</p>"),
                {"content-type": "text/html", "x-robots-tag": "none"}),
            "https://docs.example/3/y.html": (200, html_page(
                "Y", "<h1>Yankee</h1><p>yankee text should not be indexed</p>",
                robots_meta="none"), {"content-type": "text/html"}),
        }
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        self.assertGreaterEqual(result["skipped_counter"].get("noindex", 0), 2)
        urls = {r["url"] for r in result["records"]}
        self.assertNotIn("https://docs.example/3/x.html", urls)
        self.assertNotIn("https://docs.example/3/y.html", urls)

    def test_cooldown_enforced_at_start(self):
        state = {"hosts": {"docs.example": {
            "health": {"paused": False, "consecutive_failures": 1,
                       "cooldown_until": "2027-01-05T00:00:00Z"},
            "robots": {}, "fingerprints": {}}}}
        fetcher = FakeFetcher(fake_web())
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock(),
                                      hosts_state=state)
        self.assertEqual(result["counts"]["fetched"], 0)
        self.assertGreaterEqual(
            result["skipped_counter"].get("host_cooldown", 0), 1)
        self.assertEqual(fetcher.fetched, [])

    def test_retry_after_429_becomes_cooldown(self):
        pages = {"https://docs.example/3": (429, "slow down",
                 {"retry-after": "172800", "content-type": "text/html"})}
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        self.assertIn("http_429", result["stop_reasons"])
        state = {"schema_version": 1, "updated_at": None, "hosts": {}}
        at = datetime(2026, 12, 31, tzinfo=timezone.utc)
        crawler.update_hosts_state(state, sample_cfg(), result, at)
        health = state["hosts"]["docs.example"]["health"]
        cd = datetime.strptime(health["cooldown_until"],
                               "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        # Retry-After (48h) dominates the 6h first-failure backoff;
        # the small offset is the fake clock's per-call ticks.
        self.assertGreaterEqual(cd, at + timedelta(hours=48))
        self.assertLess(cd, at + timedelta(hours=48, minutes=5))
        self.assertLessEqual(
            float(state["hosts"]["docs.example"]["robots"]["ttl_hours"]), 24.0)


def _search_rec(rid, title="T", heading="H", snippet="s", source="example",
                lang="en", version="current", url=None):
    return {"id": rid, "url": url or ("https://docs.example/%s" % rid),
            "title": title, "heading": heading, "heading_path": [heading],
            "snippet": snippet, "source": source, "version": version,
            "lang": lang, "fetched_at": "2026-12-31T00:00:00Z",
            "license": {"id": "CC-BY-4.0", "url": "https://example.com/l",
                        "attribution": "Example"}}


class TestSearchContract(unittest.TestCase):
    def test_quoted_python_asyncio_returns_hits(self):
        recs = [_search_rec("a1", title="Python Guide", heading="Intro",
                            snippet="All about asyncio programming in Python."),
                _search_rec("b2", title="Python Guide", heading="Cooking",
                            snippet="cooking recipes and kitchens")]
        hits = crawler.search_records(recs, '"Python asyncio"', limit=5)
        self.assertTrue(hits)
        self.assertIn("a1", [h["id"] for h in hits])
        hits2 = crawler.search_records(recs, "Python asyncio", limit=5)
        self.assertTrue(hits2)

    def test_multiword_and_then_or_fallback(self):
        recs = [_search_rec("both", snippet="alpha and beta together"),
                _search_rec("aonly", snippet="alpha alone here")]
        hits = crawler.search_records(recs, "alpha beta", limit=5)
        self.assertEqual(hits[0]["id"], "both")
        hits2 = crawler.search_records(recs, "alpha missingterm", limit=5)
        self.assertTrue(any(h["id"] == "aonly" for h in hits2))

    def test_japanese_two_char_and_one_char(self):
        recs = [_search_rec("jp", snippet="日本語の通知に関する本文です")]
        self.assertTrue(crawler.search_records(recs, "通知", limit=5))
        self.assertTrue(crawler.search_records(recs, "通", limit=5))

    def test_wildcard_chars_are_literal(self):
        recs = [_search_rec("lit", snippet="coverage is 100%_done now"),
                _search_rec("other", snippet="coverage is 1000 coverageXdone now")]
        hits = crawler.search_records(recs, "100%_done", limit=5)
        self.assertEqual([h["id"] for h in hits], ["lit"])
        hits_pct = crawler.search_records(recs, "%", limit=5)
        self.assertEqual([h["id"] for h in hits_pct], ["lit"])
        hits_us = crawler.search_records(recs, "_", limit=5)
        self.assertEqual([h["id"] for h in hits_us], ["lit"])

    def test_nfkc_fullwidth_query(self):
        recs = [_search_rec("fw", title="Python Guide", snippet="python basics")]
        hits = crawler.search_records(recs, "Ｐｙｔｈｏｎ", limit=5)
        self.assertTrue(hits)

    def test_source_lang_version_filters(self):
        recs = [_search_rec("en1", snippet="zebra topic", source="s1", lang="en"),
                _search_rec("ja1", snippet="zebra topic", source="s2", lang="ja"),
                _search_rec("v2", snippet="zebra topic", source="s1", lang="en",
                            version="v2")]
        self.assertEqual([h["id"] for h in crawler.search_records(
            recs, "zebra", source="s2")], ["ja1"])
        self.assertEqual([h["id"] for h in crawler.search_records(
            recs, "zebra", lang="ja")], ["ja1"])
        self.assertEqual([h["id"] for h in crawler.search_records(
            recs, "zebra", version="v2")], ["v2"])


SPHINX_FIXTURE = """<html><head><title>Fixture Page</title>
<meta name="description" content="Real intro description for the fixture page.">
</head><body>
<div class="related" role="navigation"><h3>Navigation</h3>
<ul><li>index modules next previous breadcrumb junk</li></ul></div>
<div class="sphinxsidebar" role="navigation"><div class="sphinxsidebarwrapper">
<div><h4>Previous topic</h4><p class="topless">previous junk text entirely</p></div>
<div><h4>Next topic</h4><p class="topless">next junk text entirely</p></div>
<div role="note"><h3>This page</h3><ul><li>Report a bug junk</li></ul></div>
</div></div>
<div role="banner"><h2>BannerJunk</h2><p>banner junk text</p></div>
<div role="complementary"><h2>CompJunk</h2><p>complementary junk text</p></div>
<div role="contentinfo"><h2>FooterJunk</h2><p>contentinfo junk text</p></div>
<div hidden><h2>HiddenJunk</h2><p>hidden junk text</p></div>
<div aria-hidden="true"><h2>AriaJunk</h2><p>aria hidden junk text</p></div>
<div class="footer"><h2>FooterClassJunk</h2><p>footer class junk text</p></div>
<h3>Next topic</h3><p>bare next junk text <a href="/3/next.html">next link</a></p>
<div class="body" role="main">
<h1 id="main">Real Main Heading</h1>
<p>Real intro paragraph text for testing purposes here ok.</p>
<h2>Sub Section</h2>
<p>Sub text mentions contact jana@example.com and bob [at] example [dot] com here.</p>
</div>
</body></html>"""


class TestChromeAndPII(unittest.TestCase):
    def test_sphinx_chrome_excluded_and_meta_on_first_real_section(self):
        doc = extract(SPHINX_FIXTURE, "https://docs.example/3/fixture.html")
        headings = [s.heading for s in doc["sections"]]
        self.assertEqual(headings, ["Real Main Heading", "Sub Section"])
        for junk in ("Navigation", "Next topic", "Previous topic", "This page",
                     "BannerJunk", "HiddenJunk", "AriaJunk", "FooterJunk",
                     "bare next junk", "previous junk"):
            self.assertNotIn(junk, doc["whole_text"])
        self.assertNotIn("/3/next.html", doc["links"])
        cfg = sample_cfg()
        recs = crawler.build_records(
            cfg, doc, "https://docs.example/3/fixture.html",
            "https://docs.example/3/fixture.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)
        self.assertEqual(recs[0]["heading"], "Real Main Heading")
        self.assertEqual(recs[0]["snippet_strategy"], "meta_description")
        self.assertEqual(recs[0]["snippet"],
                         "Real intro description for the fixture page.")

    def test_pii_redacted_from_all_stored_fields(self):
        doc = extract(SPHINX_FIXTURE, "https://docs.example/3/fixture.html")
        cfg = sample_cfg()
        recs = crawler.build_records(
            cfg, doc, "https://docs.example/3/fixture.html",
            "https://docs.example/3/fixture.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)
        for r in recs:
            for field in ("title", "heading", "snippet"):
                self.assertFalse(contains_pii(r[field]), field)
            self.assertFalse(any(contains_pii(p) for p in r["heading_path"]))
        self.assertFalse(contains_pii(redact_pii(
            "mail a.b@example.com or x [at] y [dot] org anytime")))
        self.assertTrue(contains_pii("a.b@example.com"))

    def test_clean_records_drops_chrome_transfers_meta_redacts(self):
        chrome = _search_rec("chrome1", heading="Navigation",
                             snippet="Meta should move here.")
        chrome["snippet_strategy"] = "meta_description"
        chrome["canonical_url"] = "https://docs.example/3/page.html"
        real = _search_rec("real1", heading="Real Heading",
                           snippet="Email me at someone@example.com please")
        real["canonical_url"] = "https://docs.example/3/page.html"
        real["heading_path"] = ["Real Heading"]
        cleaned, info = crawler.clean_records([chrome, real])
        self.assertEqual([r["id"] for r in cleaned], ["real1"])
        self.assertEqual(cleaned[0]["snippet"], "Meta should move here.")
        self.assertEqual(cleaned[0]["snippet_strategy"], "meta_description")
        self.assertEqual(info["chrome_dropped_records"], 1)
        self.assertEqual(info["meta_transferred_records"], 1)
        self.assertEqual(info["pii_redacted_records"], 1)

    def test_validate_record_rejects_email(self):
        cfg = sample_cfg()
        doc = extract(html_page("T", "<h1>H</h1><p>body text here ok fine</p>"),
                      "https://docs.example/3/a.html")
        recs = crawler.build_records(
            cfg, doc, "https://docs.example/3/a.html",
            "https://docs.example/3/a.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)
        bad = dict(recs[0])
        bad["snippet"] = "contact me at hidden@example.com now"
        bad["snippet_chars"] = len(bad["snippet"])
        errs = crawler.validate_record(bad, cfg, {"docs.example"}, [])
        self.assertTrue(any("email" in e for e in errs))


class TestPIIForms(unittest.TestCase):
    POSITIVES = [
        "bob [at] example [dot] com",
        "bob[at]example[dot]com",
        "bob (at) example (dot) com",
        "bob(at)example(dot)com",
        "bob  [at]  example  [dot]  com",
        "bob [at] example.com",
        "bob [at] sub.example [dot] co [dot] uk",
        "bob at example [dot] com",
        "bob [at] example dot com",
        "bob at example dot com",
        "bob at example dot co dot uk",
        "first.last at example dot org",
        "bob - at - example - dot - com",
        "jana@example.com",
        "contact bob [at] example [dot] com please",
    ]
    NEGATIVES = [
        "look at the dot product of vectors",
        "look at this dot thing",
        "meet at noon tomorrow",
        "meet at noon dot com stuff",
        "the cat sat at noon",
        "a at b dot c",
        "look at example.com for details",
        "visit us at example dot com",
        "the dot product of two vectors is a scalar",
        "state-of-the-art dot product discussion",
        # Bare-at + literal domain is prose-indistinguishable
        # ("the resource at example.com/..."); only the bracket-at
        # literal form (in POSITIVES) is redacted.
        "bob at example.com",
        "asks for the resource at example.com/contact:",
        "served at example.com/{app-name} here",
    ]

    def test_positives_redacted_and_clean(self):
        for text in self.POSITIVES:
            with self.subTest(text=text):
                self.assertTrue(contains_pii(text), text)
                out = redact_pii(text)
                self.assertIn("[redacted]", out)
                self.assertFalse(contains_pii(out), out)
                self.assertEqual(redact_pii(out), out)

    def test_negatives_preserved(self):
        for text in self.NEGATIVES:
            with self.subTest(text=text):
                self.assertFalse(contains_pii(text), text)
                self.assertEqual(redact_pii(text), text)

    def test_all_stored_fields_extraction_build_validate_clean(self):
        cfg = sample_cfg()
        spaced = "bob [at] example [dot] com"
        doc = extract(html_page(
            "Title %s" % spaced,
            "<h1>Head %s</h1><p>Body mentions %s here ok fine.</p>" % (spaced, spaced)),
            "https://docs.example/3/a.html")
        recs = crawler.build_records(
            cfg, doc, "https://docs.example/3/a.html",
            "https://docs.example/3/a.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)
        self.assertTrue(recs)
        for r in recs:
            for field in ("title", "heading", "snippet"):
                self.assertFalse(contains_pii(r[field]), (field, r[field]))
            self.assertFalse(any(contains_pii(p) for p in r["heading_path"]))
        self.assertIn("[redacted]", recs[0]["title"])
        self.assertIn("[redacted]", recs[0]["heading"])
        self.assertIn("[redacted]", recs[0]["snippet"])
        # Validator hard-errors on a spaced bracket form in any field.
        for field, value in (
                ("snippet", "mail %s now" % spaced),
                ("title", "Title %s" % spaced),
                ("heading", "Head %s" % spaced)):
            bad = dict(recs[0])
            bad[field] = value
            if field == "snippet":
                bad["snippet_chars"] = len(value)
            errs = crawler.validate_record(bad, cfg, {"docs.example"}, [])
            self.assertTrue(any("email" in e for e in errs), (field, errs))
        bad_path = dict(recs[0])
        bad_path["heading_path"] = ["Head %s" % spaced]
        errs = crawler.validate_record(bad_path, cfg, {"docs.example"}, [])
        self.assertTrue(any("email" in e for e in errs), errs)
        # clean_records redacts a stored spaced form.
        stored = dict(recs[0])
        stored["snippet"] = "mail %s now" % spaced
        stored["snippet_chars"] = len(stored["snippet"])
        cleaned, info = crawler.clean_records([stored])
        self.assertEqual(info["pii_redacted_records"], 1)
        self.assertFalse(contains_pii(cleaned[0]["snippet"]))


def _mini_schema_errors(inst, schema, path="$"):
    """Stdlib subset JSON-Schema check (type/required/properties/
    items/additionalProperties/pattern/length/const/range)."""
    import re as _re
    errs = []
    if "const" in schema and inst != schema["const"]:
        errs.append("%s: const mismatch" % path)
    if "enum" in schema and inst not in schema["enum"]:
        errs.append("%s: enum mismatch" % path)
    typ = schema.get("type")
    types = [typ] if isinstance(typ, str) else (typ or [])

    def _type_ok(t):
        return {"object": isinstance(inst, dict),
                "array": isinstance(inst, list),
                "string": isinstance(inst, str),
                "integer": isinstance(inst, int) and not isinstance(inst, bool),
                "boolean": isinstance(inst, bool),
                "null": inst is None}.get(t, True)
    if types and not any(_type_ok(t) for t in types):
        return errs + ["%s: type mismatch" % path]
    if isinstance(inst, dict):
        for req in schema.get("required", []):
            if req not in inst:
                errs.append("%s: missing %s" % (path, req))
        props = schema.get("properties", {})
        extra_schema = schema.get("additionalProperties", True)
        for k, v in inst.items():
            if k in props:
                errs += _mini_schema_errors(v, props[k], "%s.%s" % (path, k))
            elif extra_schema is False:
                errs.append("%s: additional property %s" % (path, k))
            elif isinstance(extra_schema, dict):
                errs += _mini_schema_errors(v, extra_schema, "%s.%s" % (path, k))
    if isinstance(inst, list) and "items" in schema:
        if "maxItems" in schema and len(inst) > schema["maxItems"]:
            errs.append("%s: maxItems exceeded" % path)
        for i, v in enumerate(inst):
            errs += _mini_schema_errors(v, schema["items"], "%s[%d]" % (path, i))
    if isinstance(inst, str):
        if "maxLength" in schema and len(inst) > schema["maxLength"]:
            errs.append("%s: maxLength exceeded" % path)
        if "minLength" in schema and len(inst) < schema["minLength"]:
            errs.append("%s: minLength" % path)
        if "pattern" in schema and not _re.search(schema["pattern"], inst):
            errs.append("%s: pattern mismatch" % path)
    if isinstance(inst, (int, float)) and not isinstance(inst, bool):
        if "minimum" in schema and inst < schema["minimum"]:
            errs.append("%s: below minimum" % path)
        if "maximum" in schema and inst > schema["maximum"]:
            errs.append("%s: above maximum" % path)
    return errs


class TestTwoStrikeAndKeyMatching(unittest.TestCase):
    def _canon_mismatch_existing(self):
        recs = []
        for hid, heading in (("m1", "Tutorial"), ("m2", "Tutorial Intro")):
            r = _search_rec(hid, heading=heading,
                            snippet="tutorial text here ok")
            r["canonical_url"] = "https://docs.python.org/3/tutorial/index.html"
            r["url"] = "https://docs.python.org/3/tutorial"
            r["heading_path"] = [heading]
            r["id"] = crawler.make_record_id(
                "example", r["canonical_url"], r["heading_path"])
            recs.append(r)
        return recs

    def test_policy_skip_matches_via_fetched_url_key(self):
        existing = self._canon_mismatch_existing()
        result = {"records": [],
                  "skipped_items": [{"url": "https://docs.python.org/3/tutorial/",
                                     "reason": "robots_disallowed"}],
                  "failed_items": [], "counts": {"skipped": 1}, "partial": False}
        combined, info, pending = crawler.apply_retention(existing, result)
        self.assertEqual(combined, [])
        self.assertEqual(info["removed_policy_pages"], 1)
        self.assertEqual(info["removed_policy_sections"], 2)
        self.assertEqual(pending, {})

    def test_gone_two_strike_matches_via_final_url_key(self):
        existing = self._canon_mismatch_existing()
        first = {"records": [], "skipped_items": [],
                 "failed_items": [{"url": "https://docs.python.org/3/tutorial",
                                   "reason": "http_404", "status": 404,
                                   "final_url": "https://docs.python.org/3/tutorial/index.html"}],
                 "counts": {"failed": 1}, "partial": False}
        combined, info, pending = crawler.apply_retention(existing, first)
        self.assertEqual(len(combined), 2)  # retained on first strike
        self.assertEqual(info["retained_pending_gone_pages"], 1)
        self.assertEqual(info["removed_gone_pages"], 0)
        combined2, info2, pending2 = crawler.apply_retention(
            existing, first, pending_gone=pending)
        self.assertEqual(combined2, [])
        self.assertEqual(info2["removed_gone_pages"], 1)
        self.assertEqual(pending2, {})

    def test_success_clears_strike_and_transient_does_not_reset(self):
        existing = self._canon_mismatch_existing()
        canon = "https://docs.python.org/3/tutorial/index.html"
        gone = {"records": [], "skipped_items": [],
                "failed_items": [{"url": "https://docs.python.org/3/tutorial",
                                  "reason": "http_410", "status": 410,
                                  "final_url": canon}],
                "counts": {"failed": 1}, "partial": False}
        _c1, _i1, pend1 = crawler.apply_retention(existing, gone)
        self.assertEqual(len(pend1), 1)
        timeout_run = {"records": [], "skipped_items": [],
                       "failed_items": [{"url": "https://docs.python.org/3/tutorial",
                                         "reason": "timeout"}],
                       "counts": {"failed": 1}, "partial": False}
        _c2, info2, pend2 = crawler.apply_retention(
            existing, timeout_run, pending_gone=pend1)
        self.assertGreaterEqual(info2["retained_transient_pages"], 1)
        self.assertEqual(list(pend2.values())[0]["count"], 1)
        success_run = {"records": [dict(existing[0])], "skipped_items": [],
                       "failed_items": [], "counts": {"fetched": 1},
                       "partial": False}
        combined3, _info3, pend3 = crawler.apply_retention(
            existing, success_run, pending_gone=pend2)
        self.assertEqual(pend3, {})
        self.assertIn(canon, {r["canonical_url"] for r in combined3})

    def test_allow_shrink_bypasses_gate(self):
        existing = [_bare_gate_record(i) for i in range(20)]
        self.assertEqual(crawler.evaluate_shrink_gate(
            existing, [], {"counts": {"fetched": 0, "failed": 3}}, {},
            allow_shrink=True), [])


class TestRetryAfterAndRobotsTransport(unittest.TestCase):
    def test_single_500_retry_after_survives_success_update(self):
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/flaky.html">F</a>'), {"content-type": "text/html"}),
            "https://docs.example/3/flaky.html": (500, "boom",
                {"retry-after": "172800", "content-type": "text/html"}),
        }
        result = crawler.crawl_source(sample_cfg(), FakeFetcher(pages),
                                      now_fn=Clock())
        self.assertEqual(result["failed_counter"].get("http_5xx"), 1)
        self.assertNotIn("docs.example", result["stopped"])  # single 500
        state = {"schema_version": 1, "updated_at": None, "hosts": {}}
        at = datetime(2026, 12, 31, tzinfo=timezone.utc)
        crawler.update_hosts_state(state, sample_cfg(), result, at)
        health = state["hosts"]["docs.example"]["health"]
        cd = datetime.strptime(health["cooldown_until"],
                               "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(cd, at + timedelta(hours=48))
        self.assertLess(cd, at + timedelta(hours=48, minutes=5))
        self.assertGreaterEqual(health["consecutive_failures"], 1)
        # A later clean success (after expiry) clears the cooldown.
        clean = {"robots": {"docs.example": {
                    "available": True, "policy": "allowed", "http_status": 200,
                    "sha256": "s", "ttl_seconds": 86400,
                    "fetched_at": "2027-01-03T00:00:00Z",
                    "expires_at": "2027-01-04T00:00:00Z", "rules": None}},
                 "stopped": {}, "fingerprints": {}, "retry_after": {}}
        crawler.update_hosts_state(state, sample_cfg(), clean,
                                   at + timedelta(days=3))
        health2 = state["hosts"]["docs.example"]["health"]
        self.assertIsNone(health2["cooldown_until"])
        self.assertEqual(health2["consecutive_failures"], 0)

    def test_robots_retry_after_raises_cooldown(self):
        at = datetime(2026, 12, 31, tzinfo=timezone.utc)
        ra = crawler.iso_z(at + timedelta(hours=48))
        result = {"robots": {"docs.example": {"available": False,
                                              "http_status": 503,
                                              "sha256": "z",
                                              "policy": "unavailable"}},
                  "stopped": {}, "fingerprints": {},
                  "retry_after": {"docs.example": ra}}
        state = {"schema_version": 1, "updated_at": None, "hosts": {}}
        crawler.update_hosts_state(state, sample_cfg(), result, at)
        cd = datetime.strptime(
            state["hosts"]["docs.example"]["health"]["cooldown_until"],
            "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(cd, at + timedelta(hours=48))

    def test_robots_transport_read_is_bounded(self):
        seen = {}

        class RecordingFetcher:
            def fetch(self, url, max_bytes=None):
                seen["max_bytes"] = max_bytes
                return crawler.FetchResult(
                    status=200, final_url=url,
                    headers={"content-type": "text/plain"},
                    body=b"User-agent: *\nDisallow: /x/\n")

        info = crawler.fetch_robots("https://docs.example/", RecordingFetcher())
        self.assertTrue(info["available"])
        self.assertEqual(seen["max_bytes"], crawler.ROBOTS_MAX_BYTES)
        # Oversize body from a plain fetcher: truncated to cap+1
        # before hashing/processing, then fail-closed.
        big = "User-agent: *\n" + "#" * 600000
        info2 = crawler.fetch_robots("https://docs.example/",
                                     FakeFetcher({}, robots_text=big))
        self.assertFalse(info2["available"])
        expect = hashlib.sha256(
            big.encode()[:crawler.ROBOTS_MAX_BYTES + 1]).hexdigest()
        self.assertEqual(info2["sha256"], expect)
        # RealFetcher actually reads at most cap+1 bytes.
        reads = []

        class _Resp:
            status = 200
            headers = {"content-type": "text/plain"}

            def geturl(self):
                return "https://docs.example/robots.txt"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                reads.append(n)
                return b"User-agent: *\nDisallow: /x/\n"

        class _Opener:
            def open(self, req, timeout=None):
                return _Resp()

        real = crawler.RealFetcher()
        real._opener = _Opener()
        info3 = crawler.fetch_robots("https://docs.example/", real)
        self.assertTrue(info3["available"])
        self.assertEqual(reads, [crawler.ROBOTS_MAX_BYTES + 1])

    def test_trailing_slash_disallow_blocks_slashless_fetch(self):
        text = "User-agent: *\nDisallow: /3/x/\n"
        # Parser itself stays RFC prefix-exact...
        self.assertTrue(Robots9309.parse(text).can_fetch(
            "*", "https://docs.example/3/x"))
        # ...but the crawl-level check is conservative about the
        # trailing-slash edge created by URL normalization.
        pages = {
            "https://docs.example/3": (200, html_page("Home",
                '<h1>Home</h1><p>home text here ok</p>'
                '<a href="/3/x">X</a>'), {"content-type": "text/html"}),
            "https://docs.example/3/x": (200, html_page(
                "X", "<h1>Xray</h1><p>xray text should not be stored</p>"),
                {"content-type": "text/html"}),
        }
        fetcher = FakeFetcher(pages, robots_text=text)
        result = crawler.crawl_source(sample_cfg(), fetcher, now_fn=Clock())
        self.assertGreaterEqual(
            result["skipped_counter"].get("robots_disallowed", 0), 1)
        self.assertNotIn("https://docs.example/3/x", fetcher.fetched)
        self.assertFalse(any(r["url"].endswith("/3/x")
                             for r in result["records"]))


class TestManifestCompletenessAndSchema(unittest.TestCase):
    def test_build_manifest_always_emits_retention(self):
        cfg = sample_cfg()
        man = crawler.build_manifest(
            cfg, [], {"docs": 0, "sections": 0}, {}, 
            {"added": 0, "changed": 0, "removed": 0, "unchanged": 0},
            {"fetched": 0, "skipped": 0, "failed": 0}, {}, {}, [], [], [], 0,
            "2026-12-31T00:00:00Z", "2026-12-31T00:00:00Z", None)
        ret = man["versions"][0]["retention"]
        self.assertEqual(set(crawler.DEFAULT_RETENTION), set(ret))
        self.assertEqual(ret["removed_gone_pages"], 0)
        self.assertFalse(ret["partial"])

    def test_cmd_build_fills_missing_retention(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            TestRetentionAndGate()._build_temp_repo(root)
            mpath = root / "sources" / "example" / "manifest.json"
            man = crawler.read_json(mpath)
            del man["versions"][0]["retention"]
            crawler.write_json(mpath, man)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = crawler.main(["--root", str(root), "build"])
            self.assertEqual(rc, 0)
            man2 = crawler.read_json(mpath)
            self.assertEqual(set(crawler.DEFAULT_RETENTION),
                             set(man2["versions"][0]["retention"]))
            errors, _w = crawler.validate(root)
            self.assertEqual(errors, [])

    def test_validator_catalog_counts_source_mirror_and_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            TestRetentionAndGate()._build_temp_repo(root)
            errors, _w = crawler.validate(root)
            self.assertEqual(errors, [])
            # Catalog counts tamper is caught against the manifest.
            cat_path = root / "catalog.json"
            cat = crawler.read_json(cat_path)
            cat["sources"][0]["counts"]["sections"] += 1
            crawler.write_json(cat_path, cat)
            errors, _w = crawler.validate(root)
            self.assertTrue(any("catalog counts mismatch" in e for e in errors),
                            errors)
            cat["sources"][0]["counts"]["sections"] -= 1
            crawler.write_json(cat_path, cat)
            # source.json mirror tamper is caught.
            spath = root / "sources" / "example" / "source.json"
            sj = crawler.read_json(spath)
            sj["name"] = "Tampered"
            crawler.write_json(spath, sj)
            errors, _w = crawler.validate(root)
            self.assertTrue(any("source.json mirror mismatch" in e
                                for e in errors), errors)
        # Path-prefix check (host-only before) in validate_record.
        cfg = sample_cfg()
        doc = extract(html_page("T", "<h1>H</h1><p>body text here ok fine</p>"),
                      "https://docs.example/3/a.html")
        recs = crawler.build_records(
            cfg, doc, "https://docs.example/3/a.html",
            "https://docs.example/3/a.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)
        bad = dict(recs[0])
        bad["url"] = "https://docs.example/other/a.html"
        bad["canonical_url"] = "https://docs.example/other/a.html"
        errs = crawler.validate_record(bad, cfg, {"docs.example"}, [])
        self.assertTrue(any("path prefix" in e for e in errs), errs)

    def test_cmd_crawl_allow_shrink_writes_despite_anomaly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            TestRetentionAndGate()._build_temp_repo(root)
            before = crawler.load_existing_records(root, "example")
            orig = crawler.RealFetcher
            try:
                crawler.RealFetcher = lambda **kw: FakeFetcher(
                    fake_web(), robots_status=503)
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = crawler.main(["--root", str(root), "crawl",
                                       "--allow-shrink"])
            finally:
                crawler.RealFetcher = orig
            self.assertEqual(rc, 0)
            after = crawler.load_existing_records(root, "example")
            self.assertEqual({r["canonical_url"] for r in after},
                             {r["canonical_url"] for r in before})
            man = crawler.read_json(root / "sources" / "example" / "manifest.json")
            self.assertEqual(man["versions"][0]["counts"]["fetched"], 0)

    def test_json_schema_hand_validation(self):
        repo = Path(__file__).resolve().parent.parent
        schemas = {name: json.loads((repo / "schema" / name).read_text())
                   for name in ("index-record.schema.json",
                                "catalog.schema.json",
                                "manifest.schema.json")}
        # Live catalog/manifests/sample records satisfy the schemas.
        cat = json.loads((repo / "catalog.json").read_text())
        self.assertEqual(_mini_schema_errors(cat, schemas["catalog.schema.json"]), [])
        for src in cat["sources"]:
            man = json.loads((repo / src["manifest"]).read_text())
            self.assertEqual(
                _mini_schema_errors(man, schemas["manifest.schema.json"]), [],
                src["id"])
            recs = crawler.load_existing_records(repo, src["id"])[:1]
            for r in recs:
                self.assertEqual(_mini_schema_errors(
                    r, schemas["index-record.schema.json"]), [])
        # Negative controls: extra field / overlong snippet fail.
        cfg = sample_cfg()
        doc = extract(html_page("T", "<h1>H</h1><p>body text here ok fine</p>"),
                      "https://docs.example/3/a.html")
        good = crawler.build_records(
            cfg, doc, "https://docs.example/3/a.html",
            "https://docs.example/3/a.html", "2026-12-31T00:00:00Z",
            200, "text/html", None)[0]
        self.assertEqual(_mini_schema_errors(
            good, schemas["index-record.schema.json"]), [])
        bad = dict(good)
        bad["body"] = "full text"
        self.assertTrue(_mini_schema_errors(bad, schemas["index-record.schema.json"]))
        bad2 = dict(good)
        bad2["snippet"] = "x" * 241
        self.assertTrue(_mini_schema_errors(bad2, schemas["index-record.schema.json"]))


if __name__ == "__main__":
    unittest.main()
