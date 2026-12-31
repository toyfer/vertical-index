# Implementation notes (PoC deviations from DESIGN.md)

DESIGN.md remains the source of truth. This PoC implements it with the
following pragmatic simplifications, all covered by tests:

- **Config format**: DESIGN shows `sources/<id>/source.yml`. The PoC uses
  JSON (`config/allowlist.json` is canonical; `sources/<id>/source.json`
  mirrors each entry) because the crawler is Python-stdlib-only and must
  not depend on a YAML parser. Field names are unchanged.
- **One version**: every source publishes only `versions/current/`
  (DESIGN §8 Q5: PoC `current` only).
- **Sharding**: a single `docs.jsonl.gz` unless uncompressed size exceeds
  20 MB, in which case deferred `shards/docs-NNN.jsonl.gz` files are used
  (manifest `files[]` lists all of them either way).
- **Incremental model**: each crawl re-fetches up to `max_pages` pages
  (PoC), computes `page_hash`/section `hash`, and merges by record id:
  core-equal records are kept byte-identically (including `fetched_at` and
  the historic `page_hash`). Pages not reached in a crawl drop out of the
  shard and appear as `removed` in the manifest diff (no multi-snapshot
  `stale` retention yet; DESIGN §8 Q14).
- **`page_hash` on preserved records**: when a page changes but a section
  is unchanged, the preserved record keeps its previous `page_hash` /
  `fetched_at` (byte-identity wins over per-record freshness); the current
  `page_hash` appears on the changed/new records of that page.
- **Heading permalink cleanup**: trailing `¶` / `#` permalink markers are
  stripped from heading text; elements whose class/id marks them as
  sidebar/navigation/breadcrumb are skipped in addition to
  `nav/script/style/footer/...` subtrees.
- **Robots parsing**: adapted from `official-docs-mcp`'s RFC 9309 parser
  (`?` is a literal, longest match wins, specific UA groups replace `*`).
  Fetch outcomes: HTTP 200 parseable or explicit 404/410 → proceed;
  everything else (5xx, 401/403, 429, timeout, HTML, unparseable) →
  fail-closed `robots_unavailable`.
- **Budget semantics**: `max_pages` caps fetched
  (record-contributing) pages; total attempts are hard-capped at 4×.
  All remaining discovered URLs are counted `max_pages_exceeded`.
- **host_stopped / host_paused** added to the skip-reason enum for queued
  pages of a stopped/paused host (DESIGN §3.3 enum is exemplary).
- **CAPTCHA detection** is marker-based (`cf-challenge`,
  challenge-platform URLs, "verify you are human", …) plus the
  `cf-mitigated: challenge` header; pages merely *about* captchas are not
  flagged. On detection the host stops immediately and nothing is retried.
- **Search**: `scripts/crawler.py search` + `scripts/search_eval.py` build
  the DESIGN §6.2 FTS5 external-content index in memory
  (`docs.doc_rowid` explicit key, trigram, bm25 weights 10/8/5/1,
  `snippet()` highlights) with a `LIKE` fallback for <3-char queries.
  The thin MCP reader itself is a later repository and is not created here.
- **Validation**: SHA-256 manifest chaining, deterministic-gzip and
  byte-stable re-serialization checks, accounting sums, allowlist/license
  equality, removals, record ≤4 KiB, snippet/tag/secret scans. Email-like
  patterns in stored fields are warnings, not failures (some upstream
  pages legitimately mention addresses in author sections).
