#!/usr/bin/env python3
"""Stdlib unittest suite for vertical-index PoC (no network)."""
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import crawler
from extract import extract, make_snippet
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
                 robots_status=200):
        self.pages = pages  # url -> (status, body, headers) or FetchResult
        self.robots_text = robots_text
        self.robots_status = robots_status
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        if url.endswith("/robots.txt"):
            return crawler.FetchResult(
                status=self.robots_status, final_url=url,
                headers={"content-type": "text/plain"},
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
            crawler.write_json(root / "sources" / "example" / "manifest.json", man)
            crawler.write_catalog(root, allow)
            errors, _warnings = crawler.validate(root)
            self.assertEqual(errors, [])
            # schema files are valid JSON
            for name in ("index-record.schema.json", "catalog.schema.json",
                         "manifest.schema.json"):
                src = Path(__file__).parent.parent / "schema" / name
                json.loads(src.read_text())


if __name__ == "__main__":
    unittest.main()
