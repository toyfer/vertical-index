#!/usr/bin/env python3
"""Stdlib unittest suite: host/source-parallel crawling + Actions
matrix planning/merging (no network; fake fetchers only)."""
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import crawler
import merge_crawl_artifacts
import prepare_matrix

RUN_DT = datetime(2027, 1, 4, 3, 0, 0, tzinfo=timezone.utc)


def html_page(title, inner):
    return ("<html><head><title>%s</title></head><body>%s</body></html>"
            % (title, inner))


def cfg_for(sid, host, seed=None):
    return {
        "id": sid,
        "name": sid.title(),
        "hosts": [host],
        "languages": ["en"],
        "status": "active",
        "version": "current",
        "license": {"id": "CC-BY-4.0", "url": "https://example.com/license",
                    "attribution": "Example"},
        "seeds": [seed or ("https://%s/" % host)],
        "path_prefixes": ["/"],
        "strip_www": True,
        "trailing_slash": "strip",
        "max_pages": 10,
        "max_response_bytes": 2000000,
        "rate_limit": {"delay_seconds": 0, "timeout_seconds": 18},
        "profile": {"discovery": {"sitemap": "off", "llms_txt": "off"}},
    }


class TimedFetcher:
    """Thread-safe fake fetcher: sleeps `delay` per fetch, optionally
    records (host, monotonic start) into a shared recorder list."""

    def __init__(self, pages, delay=0.0, robots_status=200, recorder=None,
                 recorder_lock=None):
        self.pages = pages
        self.delay = delay
        self.robots_status = robots_status
        self.recorder = recorder
        self.recorder_lock = recorder_lock or threading.Lock()
        self.fetched = []

    def fetch(self, url, max_bytes=None, headers=None):
        if self.recorder is not None:
            with self.recorder_lock:
                self.recorder.append(
                    ((url.split("/")[2] if "//" in url else ""), time.monotonic()))
        with self.recorder_lock:
            self.fetched.append(url)
        if self.delay:
            time.sleep(self.delay)
        if url.endswith("/robots.txt"):
            return crawler.FetchResult(
                status=self.robots_status, final_url=url,
                headers={"content-type": "text/plain"},
                body=b"User-agent: *\nAllow: /\n")
        page = self.pages.get(url)
        if page is None:
            return crawler.FetchResult(status=404, final_url=url, body=b"gone")
        if isinstance(page, crawler.FetchResult):
            return page
        status, body, hdrs = page
        return crawler.FetchResult(
            status=status, final_url=url, headers=hdrs,
            body=body.encode() if isinstance(body, str) else body)


def _norm_result(result):
    """Scheduling/identity-free view of a crawl_source result."""
    if result is None:
        return None
    return {
        "records": crawler.serialize_records(result["records"]).decode(),
        "counts": result["counts"],
        "accounted": result["accounted"],
        "skipped_counter": result["skipped_counter"],
        "failed_counter": result["failed_counter"],
        "skipped_items": result["skipped_items"],
        "failed_items": result["failed_items"],
        "not_modified_items": result["not_modified_items"],
        "conditional": result["conditional"],
        "discovery": result["discovery"],
        "stopped": result["stopped"],
        "stop_reasons": result["stop_reasons"],
        "retry_after": result["retry_after"],
        "fingerprints": result["fingerprints"],
        "requests": result["requests"],
        "fetch_attempts": result["fetch_attempts"],
        "fetched_from": result["fetched_from"],
        "fetched_to": result["fetched_to"],
        "noheadings_fallback": result["noheadings_fallback"],
        "profile_id": result["profile_id"],
    }


def _fixed_clock_factory(cfg):
    return lambda: RUN_DT


class TestResolveWorkers(unittest.TestCase):
    def test_defaults_and_clamping(self):
        self.assertEqual(crawler.resolve_crawl_workers(None, 5, environ={}), 5)
        self.assertEqual(crawler.resolve_crawl_workers(None, 20, environ={}), 8)
        self.assertEqual(crawler.resolve_crawl_workers(None, 1, environ={}), 1)
        self.assertEqual(crawler.resolve_crawl_workers(99, 3, environ={}), 3)
        self.assertEqual(crawler.resolve_crawl_workers(2, 3, environ={}), 2)

    def test_env_and_cli_precedence(self):
        env = {crawler.CRAWL_WORKERS_ENV: "3"}
        self.assertEqual(crawler.resolve_crawl_workers(None, 5, environ=env), 3)
        self.assertEqual(crawler.resolve_crawl_workers(2, 5, environ=env), 2)
        self.assertEqual(crawler.resolve_crawl_workers(" 4 ", 5, environ={}), 4)

    def test_invalid_rejected(self):
        for bad in ("x", 0, -1, True, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    crawler.resolve_crawl_workers(bad, 3, environ={})


class TestSharedRateLimiter(unittest.TestCase):
    def _run_threads(self, fetchers_urls):
        threads = []
        for fetcher, urls in fetchers_urls:
            def job(f=fetcher, us=urls):
                for u in us:
                    f.fetch(u)
            t = threading.Thread(target=job)
            threads.append(t)
            t.start()
        for t in threads:
            t.join()

    def test_same_host_spacing_across_fetchers(self):
        recorder, lock = [], threading.Lock()
        base1 = TimedFetcher({}, recorder=recorder, recorder_lock=lock)
        base2 = TimedFetcher({}, recorder=recorder, recorder_lock=lock)
        state = crawler._HostRateState()
        f1 = crawler.RateLimitedFetcher(base1, default_delay=0.15, host_state=state)
        f2 = crawler.RateLimitedFetcher(base2, default_delay=0.15, host_state=state)
        urls1 = ["https://shared.example/p%d" % i for i in range(3)]
        urls2 = ["https://shared.example/q%d" % i for i in range(3)]
        t0 = time.monotonic()
        self._run_threads([(f1, urls1), (f2, urls2)])
        elapsed = time.monotonic() - t0
        starts = sorted(t for _, t in recorder)
        self.assertEqual(len(starts), 6)
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 0.14)  # 0.15 delay, epsilon
        self.assertGreaterEqual(elapsed, 0.7)

    def test_different_hosts_do_not_block_each_other(self):
        recorder, lock = [], threading.Lock()
        base = TimedFetcher({}, recorder=recorder, recorder_lock=lock)
        state = crawler._HostRateState()
        fa = crawler.RateLimitedFetcher(base, default_delay=0.25, host_state=state)
        fb = crawler.RateLimitedFetcher(base, default_delay=0.25, host_state=state)
        ua = ["https://a.example/p%d" % i for i in range(3)]
        ub = ["https://b.example/p%d" % i for i in range(3)]
        t0 = time.monotonic()
        self._run_threads([(fa, ua), (fb, ub)])
        elapsed = time.monotonic() - t0
        # Serialised across hosts would take ~1.25s; per-host here.
        self.assertLess(elapsed, 0.95)
        for host in ("a.example", "b.example"):
            starts = sorted(t for h, t in recorder if h == host)
            self.assertEqual(len(starts), 3)
            for a, b in zip(starts, starts[1:]):
                self.assertGreaterEqual(b - a, 0.24)

    def test_same_host_fetches_never_overlap(self):
        state = crawler._HostRateState()
        tracker = {"cur": 0, "max": 0}
        lock = threading.Lock()

        class SlowBase:
            def fetch(self, url, max_bytes=None, headers=None):
                with lock:
                    tracker["cur"] += 1
                    tracker["max"] = max(tracker["max"], tracker["cur"])
                time.sleep(0.05)
                with lock:
                    tracker["cur"] -= 1
                return crawler.FetchResult(status=200, final_url=url, body=b"ok")

        f1 = crawler.RateLimitedFetcher(SlowBase(), default_delay=0,
                                        host_state=state)
        f2 = crawler.RateLimitedFetcher(SlowBase(), default_delay=0,
                                        host_state=state)
        self._run_threads([(f1, ["https://one.example/a"] * 2),
                           (f2, ["https://one.example/b"] * 2)])
        self.assertEqual(tracker["max"], 1)

    def test_set_delay_ratchets_shared_state(self):
        recorder, lock = [], threading.Lock()
        base = TimedFetcher({}, recorder=recorder, recorder_lock=lock)
        state = crawler._HostRateState()
        f = crawler.RateLimitedFetcher(base, default_delay=0, host_state=state)
        f.set_delay("slow.example", 0.2)
        urls = ["https://slow.example/p%d" % i for i in range(3)]
        t0 = time.monotonic()
        for u in urls:
            f.fetch(u)
        self.assertGreaterEqual(time.monotonic() - t0, 0.38)
        starts = sorted(t for _, t in recorder)
        self.assertGreaterEqual(starts[1] - starts[0], 0.19)


class TestParallelCrawlSelected(unittest.TestCase):
    def _four_sources(self):
        cfgs, pages = [], {}
        for i in range(4):
            host = "h%d.example" % i
            cfgs.append(cfg_for("s%d" % i, host))
            pages["https://%s/" % host] = (200, html_page(
                "P%d" % i, "<h1>H%d</h1><p>body text %d here ok</p>" % (i, i)),
                {"content-type": "text/html"})
        return cfgs, pages

    def test_parallel_wall_time_and_identical_results(self):
        cfgs, pages = self._four_sources()
        factory = lambda cfg: TimedFetcher(pages, delay=0.2)  # noqa: E731
        kwargs = dict(fetcher_factory=factory, clock_factory=_fixed_clock_factory)
        t0 = time.monotonic()
        out1 = crawler.crawl_selected_sources(cfgs, workers=1, **kwargs)
        serial = time.monotonic() - t0
        t0 = time.monotonic()
        out4 = crawler.crawl_selected_sources(cfgs, workers=4, **kwargs)
        parallel = time.monotonic() - t0
        # 4 sources x (robots+seed) x 0.2s: serial ~1.6s, parallel ~0.4s.
        self.assertLess(parallel, serial * 0.6, (serial, parallel))
        self.assertEqual([o["source_id"] for o in out1], ["s0", "s1", "s2", "s3"])
        self.assertEqual([o["source_id"] for o in out4], ["s0", "s1", "s2", "s3"])
        for o1, o4 in zip(out1, out4):
            self.assertIsNone(o1["error"])
            self.assertEqual(o1["result"]["counts"]["fetched"], 1)
            self.assertEqual(_norm_result(o1["result"]),
                             _norm_result(o4["result"]), o1["source_id"])

    def test_source_error_and_stop_isolation(self):
        good = cfg_for("a-good", "good.example")
        bad = cfg_for("b-bad", "bad.example")
        stop = cfg_for("c-stop", "stop.example")
        pages = {
            "https://good.example/": (200, html_page(
                "G", "<h1>G</h1><p>good text here ok</p>"),
                {"content-type": "text/html"}),
            "https://stop.example/": (403, "forbidden",
                                      {"content-type": "text/html"}),
        }

        class Exploding:
            def fetch(self, url, max_bytes=None, headers=None):
                raise RuntimeError("boom")

        def factory(cfg):
            if cfg["id"] == "b-bad":
                return Exploding()
            return TimedFetcher(pages)

        cfgs = [stop, bad, good]  # input order must not matter
        for workers in (1, 3):
            outcomes = crawler.crawl_selected_sources(
                cfgs, fetcher_factory=factory, workers=workers,
                clock_factory=_fixed_clock_factory)
            self.assertEqual([o["source_id"] for o in outcomes],
                             ["a-good", "b-bad", "c-stop"])
            by_id = {o["source_id"]: o for o in outcomes}
            self.assertEqual(by_id["a-good"]["result"]["counts"]["fetched"], 1)
            self.assertIsNone(by_id["a-good"]["error"])
            self.assertIn("boom", by_id["b-bad"]["error"])
            self.assertIsNone(by_id["b-bad"]["result"])
            self.assertEqual(by_id["c-stop"]["result"]["stop_reasons"],
                             ["http_403"])
            self.assertEqual(
                by_id["c-stop"]["result"]["failed_counter"].get("http_403"), 1)
            self.assertIsNone(by_id["c-stop"]["error"])

    def test_cooldown_retry_after_and_robots_per_host(self):
        a429 = cfg_for("a429", "a429.example")
        brobots = cfg_for("brobots", "brobots.example")
        cgood = cfg_for("cgood", "cgood.example")
        pages = {
            "https://a429.example/": (429, "slow down",
                {"retry-after": "172800", "content-type": "text/html"}),
            "https://cgood.example/": (200, html_page(
                "C", "<h1>C</h1><p>good text here ok</p>"),
                {"content-type": "text/html"}),
        }

        def factory(cfg):
            if cfg["id"] == "brobots":
                return TimedFetcher(pages, robots_status=503)
            return TimedFetcher(pages)

        outcomes = crawler.crawl_selected_sources(
            [cgood, brobots, a429], fetcher_factory=factory, workers=3,
            clock_factory=_fixed_clock_factory)
        by_id = {o["source_id"]: o["result"] for o in outcomes}
        self.assertEqual(by_id["a429"]["failed_counter"].get("http_429"), 1)
        ra = crawler._parse_iso_z(by_id["a429"]["retry_after"]["a429.example"])
        self.assertIsNotNone(ra)
        self.assertGreaterEqual(ra, RUN_DT + timedelta(hours=48))
        self.assertEqual(by_id["brobots"]["counts"]["fetched"], 0)
        self.assertGreaterEqual(
            by_id["brobots"]["skipped_counter"].get("robots_unavailable", 0), 1)
        self.assertEqual(by_id["cgood"]["counts"]["fetched"], 1)
        # Deterministic merged host-health semantics (source-id order).
        state = {"schema_version": 1, "updated_at": None, "hosts": {}}
        cfg_by_id = {c["id"]: c for c in (a429, brobots, cgood)}
        for sid in sorted(by_id):
            crawler.update_hosts_state(state, cfg_by_id[sid], by_id[sid], RUN_DT)
        cd = crawler._parse_iso_z(
            state["hosts"]["a429.example"]["health"]["cooldown_until"])
        self.assertGreaterEqual(cd, RUN_DT + timedelta(hours=48))
        self.assertLess(cd, RUN_DT + timedelta(hours=48, minutes=10))
        brob_health = state["hosts"]["brobots.example"]["health"]
        self.assertEqual(brob_health["consecutive_failures"], 1)
        self.assertIsNotNone(brob_health["cooldown_until"])
        self.assertFalse(brob_health.get("paused"))
        self.assertEqual(
            state["hosts"]["cgood.example"]["health"]["last_status"], "ok")


class _FakePagesFetcher:
    """Bare fetch(url) fake (like the existing suite's FakeFetcher)."""

    def __init__(self, pages):
        self.pages = pages
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        if url.endswith("/robots.txt"):
            return crawler.FetchResult(
                status=200, final_url=url,
                headers={"content-type": "text/plain"},
                body=b"User-agent: *\nAllow: /\n")
        page = self.pages.get(url)
        if page is None:
            return crawler.FetchResult(status=404, final_url=url, body=b"gone")
        status, body, hdrs = page
        return crawler.FetchResult(
            status=status, final_url=url, headers=hdrs,
            body=body.encode() if isinstance(body, str) else body)


def _build_cmd_repo(root, sids_hosts):
    root = Path(root)
    (root / "config").mkdir(parents=True)
    (root / "_state").mkdir(parents=True)
    cfgs = [cfg_for(sid, host) for sid, host in sids_hosts]
    allow = {"schema_version": 2,
             # delay 0 in the *test* allowlist default: the cmd path
             # must stay fast; per-host delay itself is covered by
             # the shared-limiter tests above.
             "defaults": {"budget": {"delay_seconds": 0}},
             "distribution": {"base_url": "https://example/"},
             "sources": cfgs}
    crawler.write_json(root / "config" / "allowlist.json", allow)
    crawler.write_json(root / "removals.json",
                       {"schema_version": 1, "removals": []})
    crawler.write_json(root / "_state" / "hosts.json",
                       {"schema_version": 1, "updated_at": None, "hosts": {}})
    pages = {}
    for sid, host in sids_hosts:
        pages["https://%s/" % host] = (200, html_page(
            sid, "<h1>Head %s</h1><p>text for %s here ok</p>" % (sid, sid)),
            {"content-type": "text/html"})
    return pages


def _tree_bytes(root):
    root = Path(root)
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            if rel.startswith("results/"):
                continue
            out[rel] = p.read_bytes()
    return out


class TestCmdCrawlParallel(unittest.TestCase):
    def _run_main(self, root, pages, extra_args, env_workers=None):
        orig_real, orig_now = crawler.RealFetcher, crawler.now_utc
        old_env = os.environ.get(crawler.CRAWL_WORKERS_ENV)
        try:
            crawler.RealFetcher = lambda **kw: _FakePagesFetcher(pages)
            crawler.now_utc = lambda: RUN_DT
            if env_workers is None:
                os.environ.pop(crawler.CRAWL_WORKERS_ENV, None)
            else:
                os.environ[crawler.CRAWL_WORKERS_ENV] = str(env_workers)
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                return crawler.main(["--root", str(root), "crawl"] + extra_args)
        finally:
            crawler.RealFetcher = orig_real
            crawler.now_utc = orig_now
            if old_env is None:
                os.environ.pop(crawler.CRAWL_WORKERS_ENV, None)
            else:
                os.environ[crawler.CRAWL_WORKERS_ENV] = old_env

    def test_workers1_and_workersN_byte_identical_tree(self):
        sids = [("a-src", "a.example"), ("b-src", "b.example"),
                ("c-src", "c.example")]
        trees = []
        for mode, extra, envw in (("cli1", ["--workers", "1"], None),
                                  ("cli3", ["--workers", "3"], None),
                                  ("env", [], 3)):
            with tempfile.TemporaryDirectory() as td:
                pages = _build_cmd_repo(td, sids)
                rc = self._run_main(td, pages, extra, env_workers=envw)
                self.assertEqual(rc, 0, mode)
                trees.append(_tree_bytes(td))
                summary = json.loads(
                    (Path(td) / "results" / "crawl-latest.json").read_text())
                for sid, _ in sids:
                    self.assertEqual(
                        summary["sources"][sid]["counts"]["fetched"], 1)
        # manifests/shards/catalog/_state (+source.json) identical.
        self.assertEqual(trees[0], trees[1])
        self.assertEqual(trees[0], trees[2])
        self.assertIn("catalog.json", trees[0])
        self.assertIn("_state/hosts.json", trees[0])

    def test_cmd_source_error_isolation(self):
        sids = [("a-good", "good.example"), ("b-bad", "bad.example")]
        with tempfile.TemporaryDirectory() as td:
            pages = _build_cmd_repo(td, sids)
            orig_crawl = crawler.crawl_source

            def flaky(cfg, *a, **k):
                if cfg["id"] == "b-bad":
                    raise RuntimeError("bad source boom")
                return orig_crawl(cfg, *a, **k)

            crawler.crawl_source = flaky
            try:
                rc = self._run_main(td, pages, ["--workers", "2"])
            finally:
                crawler.crawl_source = orig_crawl
            self.assertEqual(rc, 3)
            root = Path(td)
            self.assertTrue((root / "sources" / "a-good" / "manifest.json").exists())
            self.assertFalse((root / "sources" / "b-bad" / "manifest.json").exists())
            summary = json.loads(
                (root / "results" / "crawl-latest.json").read_text())
            self.assertEqual(summary["sources"]["a-good"]["counts"]["fetched"], 1)
            self.assertIn("boom", summary["sources"]["b-bad"]["error"])
            hosts = crawler.read_json(root / "_state" / "hosts.json")
            self.assertEqual(
                hosts["hosts"]["good.example"]["health"]["last_status"], "ok")
            catalog = crawler.read_json(root / "catalog.json")
            self.assertEqual([s["id"] for s in catalog["sources"]], ["a-good"])

    def test_cmd_keyboardinterrupt_writes_nothing(self):
        sids = [("a-src", "a.example"), ("b-src", "b.example")]
        with tempfile.TemporaryDirectory() as td:
            pages = _build_cmd_repo(td, sids)
            root = Path(td)
            before = (root / "_state" / "hosts.json").read_bytes()
            orig_crawl = crawler.crawl_source

            def interrupted(cfg, *a, **k):
                raise KeyboardInterrupt()

            crawler.crawl_source = interrupted
            try:
                rc = self._run_main(td, pages, ["--workers", "2"])
            finally:
                crawler.crawl_source = orig_crawl
            self.assertEqual(rc, 130)
            self.assertEqual((root / "_state" / "hosts.json").read_bytes(), before)
            self.assertFalse((root / "sources" / "a-src" / "manifest.json").exists())
            self.assertFalse((root / "results" / "crawl-latest.json").exists())

    def test_cmd_invalid_workers_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            _build_cmd_repo(td, [("a-src", "a.example")])
            rc = self._run_main(td, {}, ["--workers", "0"])
            self.assertEqual(rc, 2)


class TestPrepareMatrix(unittest.TestCase):
    def _allow(self, pairs):
        return {"sources": [{"id": s, "hosts": h} for s, h in pairs]}

    def test_five_distinct_hosts_five_groups(self):
        allow = self._allow([("python", ["docs.python.org"]),
                             ("mdn", ["developer.mozilla.org"]),
                             ("cloudflare", ["developers.cloudflare.com"]),
                             ("digital-agency", ["digital.go.jp"]),
                             ("rfc", ["rfc-editor.org"])])
        matrix = prepare_matrix.build_matrix(allow)
        self.assertEqual([g["label"] for g in matrix["include"]],
                         ["cloudflare", "digital-agency", "mdn", "python", "rfc"])
        self.assertTrue(all(g["n_sources"] == 1 for g in matrix["include"]))

    def test_filter_and_unknown(self):
        allow = self._allow([("a", ["a.example"]), ("b", ["b.example"])])
        matrix = prepare_matrix.build_matrix(allow, "b,a")
        self.assertEqual([g["sources"] for g in matrix["include"]], ["a", "b"])
        with self.assertRaises(ValueError):
            prepare_matrix.build_matrix(allow, "bogus")

    def test_shared_host_sources_stay_grouped(self):
        allow = self._allow([("a", ["x.example"]),
                             ("b", ["www.x.example"]),
                             ("c", ["c.example"])])
        groups = prepare_matrix.group_sources(
            prepare_matrix.select_sources(allow))
        self.assertEqual([g["source_ids"] for g in groups], [["a", "b"], ["c"]])

    def test_chunking_caps_groups_without_splitting_hosts(self):
        pairs = [("s%02d" % i, ["h%02d.example" % i]) for i in range(25)]
        allow = self._allow(pairs)
        groups = prepare_matrix.group_sources(
            prepare_matrix.select_sources(allow), max_groups=20)
        self.assertLessEqual(len(groups), 20)
        flat = [sid for g in groups for sid in g["source_ids"]]
        self.assertEqual(flat, sorted(s for s, _ in pairs))
        # A shared-host trio is never split by chunking.
        pairs2 = [("trio1", ["shared.example"]),
                  ("trio2", ["www.shared.example"]),
                  ("trio3", ["shared.example"])] + \
                 [("u%02d" % i, ["u%02d.example" % i]) for i in range(20)]
        allow2 = self._allow(pairs2)
        groups2 = prepare_matrix.group_sources(
            prepare_matrix.select_sources(allow2), max_groups=20)
        self.assertLessEqual(len(groups2), 20)
        self.assertIn(["trio1", "trio2", "trio3"],
                      [g["source_ids"] for g in groups2])

    def test_cli_emits_compact_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir(parents=True)
            crawler.write_json(root / "config" / "allowlist.json",
                               self._allow([("only", ["only.example"])]))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = prepare_matrix.main(["--root", str(root)])
            self.assertEqual(rc, 0)
            matrix = json.loads(out.getvalue())
            self.assertEqual(matrix["include"][0]["sources"], "only")


def _bare_record(sid, host, i):
    return {"id": "%016x" % (i + 1),
            "url": "https://%s/p%d" % (host, i),
            "canonical_url": "https://%s/p%d" % (host, i),
            "title": "T", "heading": "H", "heading_path": ["H"],
            "snippet": "s", "lang": "en", "source": sid,
            "version": "current", "fetched_at": "2026-12-31T00:00:00Z",
            "content_type": "text/html", "status": 200,
            "license": {"id": "CC-BY-4.0", "url": "https://example.com/l",
                        "attribution": "Example"},
            "robots_allowed": True, "noindex": False, "noarchive": False,
            "hash": "0" * 64, "page_hash": "0" * 64, "lastmod": None,
            "snippet_chars": 1, "snippet_strategy": "lead",
            "profile_id": "x" * 32, "schema_version": 2}


class TestMergeArtifacts(unittest.TestCase):
    def _setup(self, root, bad_fails=True):
        root = Path(root)
        (root / "config").mkdir(parents=True)
        (root / "_state").mkdir(parents=True)
        sids = [("a-good", "a.example"), ("b-bad", "b.example")]
        allow = {"schema_version": 2,
                 "distribution": {"base_url": "https://example/"},
                 "sources": [cfg_for(s, h) for s, h in sids]}
        crawler.write_json(root / "config" / "allowlist.json", allow)
        crawler.write_json(root / "removals.json",
                           {"schema_version": 1, "removals": []})
        base_files = {}
        for sid, host in sids:
            files, _stats = crawler.write_shards(
                root, sid, "current", [_bare_record(sid, host, 0)])
            rel = files[0]["path"]
            man = {"schema_version": 2, "source_id": sid,
                   "updated_at": "2026-12-31T00:00:00Z",
                   "versions": [{"version": "current", "files": files}]}
            crawler.write_json(root / "sources" / sid / "manifest.json", man)
            base_files[sid] = {"manifest": (root / "sources" / sid
                                            / "manifest.json").read_bytes(),
                               "shard": (root / rel).read_bytes(),
                               "rel": rel}
        crawler.write_json(root / "_state" / "hosts.json", {
            "schema_version": 1, "updated_at": "2026-12-31T00:00:00Z",
            "hosts": {"a.example": {"health": {"last_status": "ok"}},
                      "b.example": {"health": {"last_status": "ok"}}}})
        crawler.write_json(root / "_state" / "pending-gone.json", {
            "schema_version": 1, "updated_at": "2026-12-31T00:00:00Z",
            "sources": {"a-good": {}, "b-bad": {}}})
        crawler.write_json(root / "_state" / "conditional.json", {
            "schema_version": 1, "updated_at": "2026-12-31T00:00:00Z",
            "sources": {"a-good": {}, "b-bad": {}}})
        # Artifacts
        adir = root / "artifacts"
        for sid, host in sids:
            gdir = adir / ("crawl-%s" % sid)
            (gdir / "state").mkdir(parents=True)
            (gdir / "sources" / sid / "versions" / "current").mkdir(parents=True)
            new_shard = ("new-shard-%s" % sid).encode()
            (gdir / "sources" / sid / "versions" / "current"
             / "docs.jsonl.gz").write_bytes(new_shard)
            files = [{"path": "sources/%s/versions/current/docs.jsonl.gz" % sid,
                      "sha256": "0" * 64, "bytes": len(new_shard), "records": 1}]
            crawler.write_json(gdir / "sources" / sid / "manifest.json", {
                "schema_version": 2, "source_id": sid,
                "updated_at": "2027-01-04T03:00:00Z",
                "versions": [{"version": "current", "files": files}]})
            crawler.write_json(gdir / "sources" / sid / "source.json",
                               {"id": sid})
            crawler.write_json(gdir / "meta.json",
                               {"label": sid, "sources": sid,
                                "crawl_outcome": "success"})
            entry = {"counts": {"fetched": 1}}
            if sid == "b-bad" and bad_fails:
                entry = {"error": "shrink gate: fetched=0", "counts": {}}
            crawler.write_json(gdir / "result.json", {"sources": {sid: entry}})
            crawler.write_json(gdir / "state" / "hosts.json", {
                "schema_version": 1, "updated_at": "2027-01-04T03:00:00Z",
                "hosts": {host: {"health": {"last_status": "from-artifact-%s" % sid}}}})
            crawler.write_json(gdir / "state" / "pending-gone.json", {
                "schema_version": 1, "updated_at": "2027-01-04T03:00:00Z",
                "sources": {sid: {"strike-%s" % sid: {"count": 1}}}})
            crawler.write_json(gdir / "state" / "conditional.json", {
                "schema_version": 1, "updated_at": "2027-01-04T03:00:00Z",
                "sources": {sid: {"entry-%s" % sid: {"etag": '"v1"'}}}})
        return base_files

    def test_partial_failure_merges_state_but_not_failed_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = self._setup(root, bad_fails=True)
            summary = merge_crawl_artifacts.merge_artifacts(
                root, root / "artifacts")
            self.assertFalse(summary["all_ok"])
            self.assertEqual(summary["ok_sources"], ["a-good"])
            self.assertEqual(summary["failed_sources"], ["b-bad"])
            self.assertEqual(summary["missing_sources"], [])
            # Good source: new manifest + shard copied.
            man = crawler.read_json(root / "sources" / "a-good" / "manifest.json")
            self.assertEqual(man["updated_at"], "2027-01-04T03:00:00Z")
            self.assertEqual(
                (root / "sources" / "a-good" / "versions" / "current"
                 / "docs.jsonl.gz").read_bytes(), b"new-shard-a-good")
            # Failed source: base snapshot byte-identical.
            self.assertEqual(
                (root / "sources" / "b-bad" / "manifest.json").read_bytes(),
                base["b-bad"]["manifest"])
            self.assertEqual(
                (root / base["b-bad"]["rel"]).read_bytes(),
                base["b-bad"]["shard"])
            # _state: both hosts/slices merged despite the failure.
            hosts = crawler.read_json(root / "_state" / "hosts.json")
            self.assertEqual(hosts["hosts"]["a.example"]["health"]["last_status"],
                             "from-artifact-a-good")
            self.assertEqual(hosts["hosts"]["b.example"]["health"]["last_status"],
                             "from-artifact-b-bad")
            self.assertEqual(hosts["updated_at"], "2027-01-04T03:00:00Z")
            pending = crawler.read_json(root / "_state" / "pending-gone.json")
            self.assertIn("strike-b-bad", pending["sources"]["b-bad"])
            cond = crawler.read_json(root / "_state" / "conditional.json")
            self.assertIn("entry-b-bad", cond["sources"]["b-bad"])

    def test_all_ok_and_github_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, bad_fails=False)
            out_file = root / "gh_output.txt"
            old = os.environ.get("GITHUB_OUTPUT")
            os.environ["GITHUB_OUTPUT"] = str(out_file)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = merge_crawl_artifacts.main(
                        ["--root", str(root), "--artifacts",
                         str(root / "artifacts")])
            finally:
                if old is None:
                    os.environ.pop("GITHUB_OUTPUT", None)
                else:
                    os.environ["GITHUB_OUTPUT"] = old
            self.assertEqual(rc, 0)
            lines = dict(line.split("=", 1)
                         for line in out_file.read_text().splitlines())
            self.assertEqual(lines["all_ok"], "true")
            self.assertEqual(lines["failed_sources"], "")

    def test_missing_artifact_is_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, bad_fails=False)
            # Remove one artifact entirely.
            import shutil
            shutil.rmtree(root / "artifacts" / "crawl-b-bad")
            summary = merge_crawl_artifacts.merge_artifacts(
                root, root / "artifacts")
            self.assertFalse(summary["all_ok"])
            self.assertEqual(summary["missing_sources"], ["b-bad"])


class TestSnippetTagNeutralization(unittest.TestCase):
    def test_attribute_bearing_tag_mention_is_neutralized(self):
        # Found live (MDN discusses `<div id="error-content">` code):
        # the publish cleaning pass must emit a snippet the validator
        # accepts, without weakening the validator itself.
        cfg = cfg_for("example", "docs.example")
        rec = _bare_record("example", "docs.example", 0)
        rec["profile_id"] = crawler.profile_and_id(cfg)[1]
        rec["snippet"] = ('It also hides elements with class="hidden", '
                          'which means the extension hides the '
                          '<div id="error-content"... element by default.')
        rec["snippet_chars"] = len(rec["snippet"])
        errs = crawler.validate_record(rec, cfg, {"docs.example"}, [])
        self.assertTrue(any("HTML tag" in e for e in errs), errs)
        cleaned, info = crawler.clean_records([rec])
        self.assertEqual(len(cleaned), 1)
        self.assertNotIn("<div", cleaned[0]["snippet"])
        self.assertEqual(cleaned[0]["snippet_chars"],
                         len(cleaned[0]["snippet"]))
        errs2 = crawler.validate_record(cleaned[0], cfg, {"docs.example"}, [])
        self.assertFalse(any("HTML tag" in e for e in errs2), errs2)
        # Idempotent: a second pass changes nothing further.
        again, _ = crawler.clean_records(cleaned)
        self.assertEqual(again, cleaned)


class TestWorkflowYaml(unittest.TestCase):
    def test_crawl_workflow_structure(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not available")
        repo = Path(__file__).resolve().parent.parent
        text = (repo / ".github" / "workflows" / "crawl.yml").read_text()
        doc = yaml.safe_load(text)
        triggers = doc.get(True) or doc.get("on")  # PyYAML: `on` -> True
        self.assertEqual(triggers["schedule"][0]["cron"], "0 3 * * 1")
        inputs = triggers["workflow_dispatch"]["inputs"]
        for key in ("full", "sources", "limit_pages", "force_unpause"):
            self.assertIn(key, inputs)
        # Recurring auto-discovery: scheduled runs always prospect/
        # trial/promote; manual dispatch opts in explicitly.
        for key in ("discover", "trial_candidates", "promote_candidates",
                    "auto_discovery", "trial_batch"):
            self.assertIn(key, inputs)
        self.assertFalse(inputs["auto_discovery"]["default"])
        merge_text = text[text.index("\n  merge:"):]
        self.assertIn("github.event_name == 'schedule'", merge_text)
        self.assertIn("continue-on-error: true", merge_text)
        self.assertIn("Revert prospect changes on auto-discovery failure",
                      merge_text)
        self.assertEqual(text.count("gh workflow run crawl.yml"), 1)
        self.assertIn("--auto-candidates", merge_text)
        self.assertIn("promoted_sources", merge_text)
        self.assertEqual(doc["concurrency"]["group"], "crawl-index")
        self.assertFalse(doc["concurrency"]["cancel-in-progress"])
        self.assertEqual(set(doc["jobs"]), {"prepare", "crawl", "merge"})
        crawl = doc["jobs"]["crawl"]
        self.assertFalse(crawl["strategy"]["fail-fast"])
        self.assertEqual(crawl["strategy"]["max-parallel"], 20)
        self.assertIn("fromJSON(needs.prepare.outputs.matrix)",
                      crawl["strategy"]["matrix"])
        self.assertEqual(crawl["timeout-minutes"], 45)
        self.assertEqual(crawl["runs-on"], "ubuntu-24.04")
        self.assertEqual(doc["jobs"]["merge"]["needs"], ["prepare", "crawl"])
        self.assertEqual(doc["jobs"]["prepare"]["timeout-minutes"], 45)
        self.assertEqual(doc["jobs"]["merge"]["timeout-minutes"], 45)
        self.assertIn("mkdir -p results", text)
        self.assertIn("merge-multiple: false", text)
        self.assertNotIn("merge-multiple-files", text)
        # No secret material is referenced beyond the Pages dispatch token.
        self.assertNotIn("secrets.", text)
        self.assertEqual(text.count("gh workflow run pages.yml"), 1)


if __name__ == "__main__":
    unittest.main()
