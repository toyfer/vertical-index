# Implementation notes (deviations from DESIGN.md)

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
- **Incremental model + retention (P0, replaces the earlier
  drop-unreached-pages behaviour)**: each crawl re-fetches up to
  `max_pages` pages, computes `page_hash`/section `hash`, and merges by
  record id: core-equal records are kept byte-identically (including
  `fetched_at` and the historic `page_hash`). Pages not successfully
  fetched in a run — transient failure (timeout/5xx/429/403/...),
  host stopped/paused/in-cooldown, `robots_unavailable`,
  `max_pages_exceeded`, or simply unseen in a partial/
  `--limit-pages` crawl — keep their previously published records
  verbatim (`retained_transient_*` / `retained_not_attempted_*` in the
  manifest `retention` block, which every version now always
  carries — `build` fills zero/default retention and folds in its
  own removal/cleaning counters). Policy outcomes
  (robots-disallow/noindex/noarchive/nosnippet/removals) delete
  prior records immediately. 404/410 is **two-strike**: the first
  encounter retains records and persists a strike in
  `_state/pending-gone.json` (shown as `retained_pending_gone_*` /
  `pending_gone_pages`); a second consecutive encounter deletes
  them (`removed_gone_*`). Success/policy clears a strike;
  transient/unseen runs neither confirm nor reset it. Matching
  uses all identity keys (prior canonical + record URL; audit
  `url`/`final_url`/`canonical_url`), fixing canonical != fetched
  pages (e.g. python `/3/tutorial` under `/index.html`). This
  resolves DESIGN §5.3/§8 Q14 in favour of
  retain-until-confirmed-removal, hardened against single-fetch
  deletion flaps.
- **Shrink gate (P0)**: before any shard/manifest is written, a
  per-source anomaly gate (`evaluate_shrink_gate`) fails the run on
  `fetched=0`, >30% record/page drop vs the prior snapshot, fetched
  below 20% of prior docs (explicit `--limit-pages` partials exempt —
  retention is their protection), failure-rate >50%, or >30% of prior
  sections removed by policy/confirmed-gone outcomes (first-strike
  404/410 pages are retained and do not count). On gate failure the
  prior snapshot stays on disk, exit code is 3, and host health and
  pending-gone strikes are still updated/persisted.
  `--allow-shrink` is the reviewed operator override (unit- and
  command-tested).
- **`page_hash` on preserved records**: when a page changes but a section
  is unchanged, the preserved record keeps its previous `page_hash` /
  `fetched_at` (byte-identity wins over per-record freshness); the current
  `page_hash` appears on the changed/new records of that page.
- **Heading permalink cleanup + Sphinx chrome exclusion (P0)**:
  trailing `¶` / `#` permalink markers are stripped from heading text.
  Extraction now also skips `role=navigation/complementary/banner/
  contentinfo/search` subtrees, `[hidden]`, `aria-hidden="true"`,
  `<header>`, and `.related`/`footer`/sidebar class containers (with a
  correct nested-element depth tracker — the previous tracker let an
  inner `</div>` prematurely end a skipped sphinxsidebar). Bare
  Sphinx chrome headings (`Navigation`, `Next topic`, `Previous
  topic`, `This page`) are discarded with their following prose and
  links, so the meta-description snippet lands on the first real
  content section. A deterministic `clean_records` pass applies the
  same rules to already-stored records at `build`/`crawl` time
  (dropping chrome sections and transferring their meta-description
  snippet to the intended first section); it is idempotent. Schema
  stays v1 — no lxml migration in P0.
- **Robots parsing**: adapted from `official-docs-mcp`'s RFC 9309 parser
  (`?` is a literal, longest match wins, specific UA groups replace `*`).
  Fetch outcomes: HTTP 200 parseable or explicit 404/410 → proceed;
  everything else (5xx, 401/403, 429, timeout, HTML, unparseable) →
  fail-closed `robots_unavailable`.
- **Robots transport/caching (P0)**: robots.txt is fetched with manual
  redirects (≤5, loop-safe, final host must match the requested host),
  a 500 KiB cap enforced at the transport read (at most 500 KiB + 1
  byte is read; plain fetchers' bodies are truncated to the same
  bound before processing), and fail-closed handling as above.
  Crawl-level robots checks also cover the raw pre-normalization URL
  and its trailing-slash variant, so `Disallow: /x/` blocks a
  slashless `/x` fetch (the RFC 9309 parser stays prefix-exact).
  TTL is
  `Cache-Control: max-age` when sent, else 24 h (RFC 9309 SHOULD
  ≤24 h; the PoC previously hardcoded 168 h). Deviation from DESIGN
  §5.5's "summary only": `_state/hosts.json` additionally stores the
  *structured parsed rules* (agents + allow/disallow patterns +
  crawl-delay, capped by the 500 KiB fetch limit) so a fresh cached
  policy can be reused without re-fetching; the raw body is never
  stored. Page fetching uses the same manual-redirect loop: every
  hop and the final URL are allowlist/robots/removals-checked before
  fetching/storing (a same-host redirect into a Disallow prefix
  blocks). `Retry-After` (seconds or HTTP-date) on 429/5xx/robots
  responses raises the host cooldown (bounded backoff, ≤7 days) —
  including a single 500 that does not stop the host, which a
  success update previously cleared; a future `Retry-After` is not
  cleared until it expires and a later run succeeds without one.
  `cooldown_until` is enforced at crawl start (`host_cooldown`).
- **Budget semantics**: `max_pages` caps fetched
  (record-contributing) pages; total attempts are hard-capped at 4×.
  All remaining discovered URLs are counted `max_pages_exceeded`
  (and their prior records retained, per above).
- **host_stopped / host_paused / host_cooldown** added to the skip-reason
  enum for queued pages of a stopped/paused/cooldown host (DESIGN §3.3
  enum is exemplary).
- **CAPTCHA detection** is marker-based (`cf-challenge`,
  challenge-platform URLs, "verify you are human", …) plus the
  `cf-mitigated: challenge` header; pages merely *about* captchas are not
  flagged. On detection the host stops immediately and nothing is retried.
- **X-Robots-Tag / meta robots (P0)**: `none` expands to
  `noindex`+`noarchive`; `noindex`/`noarchive`/`nosnippet` skip the page
  (policy removal of prior records), `nofollow` stops link following.
- **Search (P0 contract)**: `scripts/crawler.py search` +
  `scripts/search_eval.py` build the DESIGN §6.2 FTS5 external-content
  index in memory (`docs.doc_rowid` explicit key, trigram, bm25 weights
  10/8/5/1, `snippet()` highlights). The P0 query pipeline
  NFKC-normalizes and tokenizes on whitespace/punctuation, runs
  multi-term AND (quoted terms), falls back to OR, then to an
  escaped-LIKE path (AND→OR) that also handles <3-char tokens such as
  2-char CJK; `%`/`_`/`\` are matched literally. `--source/--lang/
  --version` filters apply everywhere. (Previously the whole query was
  a single FTS phrase, so multiword queries such as "Python asyncio"
  returned 0 hits.) The thin MCP reader itself is a later repository
  and is not created here.
- **PII (P0)**: email addresses and obfuscated contact patterns are
  redacted from title/heading/heading_path/snippet at extraction, at
  record building, and by the `build` cleaning pass. Bracket/paren
  forms allow optional spacing around every `[at]`/`(at)`/
  `[dot]`/`(dot)` token (`name [at] host [dot] tld` included; the
  pre-fix regex required unspaced tokens and leaked spaced forms
  that the validator also missed, since both shared it). The
  bare-word `name at host dot tld` form is guarded (known TLD, no
  prose stopword local/host) so ordinary English ("look at the dot
  product", live "resource at example.com/contact" prose) is not
  corrupted; bare-at + literal-domain is intentionally unmatched
  (bracket-at + literal still matches). `validate` treats any
  remaining pattern as an error (previously a warning; the 10
  public RFC author-address snippets that warned are redacted in
  the published data; live records scan 0 hits under the fixed
  definitions).
- **Validation**: SHA-256 manifest chaining, deterministic-gzip and
  byte-stable re-serialization checks, accounting sums, allowlist/license
  equality, removals, record ≤4 KiB, snippet/tag/secret scans, robots
  TTL ≤24 h, retention-accounting consistency for
  `robots_unavailable`-only snapshots (retained records are allowed
  when the manifest retention block explains them), catalog↔manifest
  counts + manifest-path consistency, complete `retention{}` on
  every version, `source.json` mirror equality, per-record
  path-prefix (not just host) checks, and pending-gone state shape.
  Tests additionally run a stdlib hand JSON-Schema validation
  (subset) over the live catalog/manifests/records plus negative
  controls — runtime stays stdlib-only, no new dependencies.
- **Workflow health persistence (P0)**: `cmd_crawl` updates and saves
  `_state/hosts.json` even when the shrink gate (or another per-source
  failure) rejects a source's data, and the workflow's
  persist-health step now runs `always()` — including validation
  failures — committing only `_state/` (hosts health plus
  pending-gone strikes, saved under the same rule) when the index
  commit did not run. Fingerprints still only move on per-host
  success.
