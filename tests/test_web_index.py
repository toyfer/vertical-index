"""Tests for the Pages web-search build (scripts/build_web_index.py).

Builds the real web index into a temp dir (no network) and checks the
metadata-only invariant, determinism, and — when Node is available — the
JS core tests / syntax. No full text may appear in the generated shards.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_web_index  # noqa: E402

PROHIBITED = {
    "text", "body", "content", "html", "raw", "markdown", "full_text",
    "paragraphs", "page_text", "article_text", "hash", "page_hash",
}
ALLOWED_RECORD_KEYS = {"i", "u", "t", "h", "hp", "hpt", "s", "l", "lm"}


def all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from all_keys(v)


class TestWebIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "search"
        cls.meta = build_web_index.build(ROOT, cls.out)
        cls.catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_meta_totals_match_catalog(self):
        expected = sum(s["counts"]["sections"] for s in self.catalog["sources"])
        self.assertEqual(self.meta["total_records"], expected)
        self.assertEqual(sum(s["records"] for s in self.meta["shards"]), expected)
        self.assertEqual({s["id"] for s in self.meta["sources"]},
                         {s["id"] for s in self.catalog["sources"]})
        for shard in self.meta["shards"]:
            self.assertTrue(shard["profile_id"])
            self.assertTrue(shard["license"]["id"])
            f = self.out / shard["file"]
            self.assertTrue(f.exists())
            self.assertEqual(f.stat().st_size, shard["bytes"])

    def test_shards_metadata_only_and_snippet_cap(self):
        seen_ids = set()
        for shard in self.meta["shards"]:
            payload = json.loads((self.out / shard["file"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["source"], shard["source"])
            self.assertEqual(payload["version"], shard["version"])
            self.assertTrue(payload["profile_id"])
            self.assertEqual(len(payload["records"]), shard["records"])
            for rec in payload["records"]:
                self.assertLessEqual(set(rec.keys()), ALLOWED_RECORD_KEYS)
                self.assertLessEqual(len(rec.get("s", "")), 240)
                self.assertNotIn(rec["i"], seen_ids)
                seen_ids.add(rec["i"])
        self.assertEqual(len(seen_ids), self.meta["total_records"])

    def test_no_prohibited_keys_anywhere_in_shards(self):
        for shard in self.meta["shards"]:
            payload = json.loads((self.out / shard["file"]).read_text(encoding="utf-8"))
            bad = PROHIBITED & set(all_keys(payload.get("records", [])))
            # "content" etc. must never appear as a *record* key; wrapper keys
            # (source/version/profile_id/license/records) are fine.
            self.assertEqual(bad, set(), f"{shard['file']}: {sorted(bad)}")

    def test_build_is_deterministic(self):
        with tempfile.TemporaryDirectory() as td:
            out2 = Path(td) / "search"
            meta2 = build_web_index.build(ROOT, out2)
            self.assertEqual(meta2, self.meta)
            for shard in self.meta["shards"]:
                a = (self.out / shard["file"]).read_bytes()
                b = (out2 / shard["file"]).read_bytes()
                self.assertEqual(a, b, shard["file"])

    def test_compact_round_trip_matches_published_records(self):
        # Reconstruct heading/heading_path per the documented compact rules
        # and compare against the published docs.jsonl.gz records.
        import gzip
        orig = {}
        for src in self.catalog["sources"]:
            for v in src["versions"]:
                with gzip.open(ROOT / v["docs_path"], "rt", encoding="utf-8") as fh:
                    for line in fh:
                        r = json.loads(line)
                        orig[r["id"]] = r
        for shard in self.meta["shards"]:
            payload = json.loads((self.out / shard["file"]).read_text(encoding="utf-8"))
            for c in payload["records"]:
                o = orig[c["i"]]
                hp = [c["t"]] + c["hpt"] if "hpt" in c else (c.get("hp") or [c["t"]])
                heading = c.get("h") or hp[-1]
                self.assertEqual((c["u"], c["t"], c["s"]), (o["url"], o["title"], o["snippet"]))
                self.assertEqual(hp, o["heading_path"])
                self.assertEqual(heading, o["heading"])
                self.assertEqual(c.get("l") or "", o["lang"])

    def test_pages_workflow_wires_web_build(self):
        yml = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("build_web_index.py", yml)
        self.assertIn("_site/search", yml)
        self.assertIn("cp web/index.html", yml)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_node_core_tests_and_syntax(self):
        for f in ("web/core.mjs", "web/app.mjs", "web/core.test.mjs"):
            r = subprocess.run(["node", "--check", f], cwd=ROOT,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, f"{f}: {r.stderr}")
        r = subprocess.run(["node", "--test", "web/core.test.mjs"], cwd=ROOT,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
