#!/usr/bin/env python3
"""Local search-quality smoke eval over the generated index (PoC helper).

Builds the same FTS5 (trigram) index the thin MCP reader will use, runs a
small fixed query set (EN + JP) and reports Recall@5 by expected URL
substring. Not part of the index data; run manually:
  python3 scripts/search_eval.py [--root .] [--limit 5]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crawler

QUERIES = [
    # (query, expected url substring, source or None)
    ("asyncio", "asyncio", "python"),
    ("JavaScript", "JavaScript", "mdn"),
    ("HTTP", "HTTP", None),
    ("Workers", "workers", "cloudflare"),
    ("デジタル", "digital.go.jp", "digital-agency"),
    ("RFC 9110", "rfc9110", "rfc"),
]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(crawler.default_root()))
    ap.add_argument("--limit", type=int, default=5)
    args = ap.parse_args(argv)
    records = crawler.load_catalog_records(args.root)
    if not records:
        print(json.dumps({"error": "no_index_records"}, ensure_ascii=False))
        return 1
    details, hits = [], 0
    for query, expected, source in QUERIES:
        results = crawler.search_records(records, query, limit=args.limit,
                                         source=source)
        ok = any(expected in r["url"] for r in results)
        hits += 1 if ok else 0
        details.append({"query": query, "source": source, "expected_substring": expected,
                        "hit_at_limit": ok,
                        "top_urls": [r["url"] for r in results[:3]]})
    report = {"records": len(records), "queries": len(QUERIES),
              "recall_at_limit": hits / len(QUERIES) if QUERIES else 0,
              "details": details}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
