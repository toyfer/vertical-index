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
    # Expanded P0 set (37 queries): original 6 plus quoted/multiword,
    # CJK and cross-source queries. Several multiword queries missed
    # entirely under the old phrase-only search (recall@5 18/37 before
    # the P0 search-contract fix; the old 6-query set reported 5/6).
    ("asyncio", "asyncio", "python"),
    ("JavaScript", "JavaScript", "mdn"),
    ("HTTP", "HTTP", None),
    ("Workers", "workers", "cloudflare"),
    ("デジタル", "digital.go.jp", "digital-agency"),
    ("RFC 9110", "rfc9110", "rfc"),
    ('"Python asyncio"', "asyncio", "python"),
    ("Python asyncio", "python", "python"),
    ("weak references", "stdlib2", "python"),
    ("binary data record layouts", "struct", "python"),
    ("output formatting", "stdlib2", "python"),
    ("threading module", "threading", "python"),
    ("regular expressions", "library/re", "python"),
    ("HTML elements", "HTML", "mdn"),
    ("WebSocket", "WebSocket", "mdn"),
    ("AbortSignal", "AbortSignal", "mdn"),
    ("CORS preflight", "CORS", "mdn"),
    ("Content Security Policy", "CSP", "mdn"),
    ("HTTP caching", "Caching", "mdn"),
    ("CSS cascade", "CSS", "mdn"),
    ("accessibility", "Accessibility", "mdn"),
    ("Wrangler Workers", "workers", "cloudflare"),
    ("D1 database", "d1", "cloudflare"),
    ("R2 storage", "r2", "cloudflare"),
    ("browser rendering", "browser", "cloudflare"),
    ("デジタル庁", "digital.go.jp", "digital-agency"),
    ("マイナンバー", "mynumber", "digital-agency"),
    ("保険証", "insurance-card", "digital-agency"),
    ("通知", "digital.go.jp", "digital-agency"),
    ("RFC 9110 HTTP semantics", "rfc9110", "rfc"),
    ("TLS 1.3", "rfc8446", "rfc"),
    ("QUIC RFC 9000", "rfc9000", "rfc"),
    ("JSON RFC", "rfc8259", "rfc"),
    ("WebSocket RFC", "rfc6455", "rfc"),
    ("URI generic syntax", "rfc3986", "rfc"),
    ("base64 encoding", "rfc4648", "rfc"),
    ("ABNF augmented Backus-Naur", "rfc5234", "rfc"),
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
