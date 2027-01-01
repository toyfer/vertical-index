# Implementation notes (deviations from DESIGN.md)

DESIGN.md remains the source of truth. This PoC implements it with the
following pragmatic simplifications, all covered by tests:

> **2026-12-31 docs revision; S1 implemented 2027-01-01:** DESIGN §11
> (opt-out policy C, automated exploration, search-mcp replacement
> north star, schema v3) is the direction. S1 landed the
> prospecting → trial → auto-promotion slice
> (`scripts/prospect.py`, `_state/candidates.json`,
> `config/frontiers.json`), `max-snippet` enforcement, and
> best-effort TDM/login/paywall signal detection. Still **not**
> implemented: v3 record/catalog/manifest fields (published
> schema stays v2, `profile_id`s unchanged), mosaic budget in the
> published crawl (trial-only in S1), Worker serving, and
> search-mcp replacement. See the S1 section below for the exact
> deviations; the older sections still describe P0/P1 accurately.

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

## P1 (schema v2, profiles, discovery, conditional GET, Pages)

Runtime remains **Python standard library only** — no new
dependencies (no lxml/protego/jsonschema; schema checks in tests
are a hand-rolled stdlib subset, as in P0). New module
`scripts/discovery.py` (sitemap/llms parsing). Deviations and
decisions vs DESIGN/SCHEMA:

- **Profiles (schema v2)**: `config/allowlist.json` gained a
  `defaults` layer and per-source `profile` overrides; the
  normalised effective profile (defaults ← legacy budget fields ←
  profile) is hashed (`profile_id`, 32 hex) into every manifest
  (full profile included) and every record. Guardrails in
  `effective_profile()`/`validate()`: unknown keys rejected;
  robots/noindex/noarchive/nosnippet/allowlist/license/removals/
  PII are not profile keys at all; numeric caps only tighten
  (vs defaults and vs legacy caps; snippet ≤240 hard; delay only
  grows, rps only shrinks); include prefixes may only narrow;
  metadata echoes must match the source. Legacy fields exceeding
  global caps are clamped in derivation and flagged by `validate`
  (a legacy `delay_seconds: 0` means "unset" → global 1 s).
  Migration v1→v2 is stamp-only (`migrate_records` in
  `build`/`crawl`): ids/URLs/hashes/counts unchanged.
- **Discovery**: order seeds → sitemap (lastmod-desc) → llms.txt
  links → BFS (depth ≤ profile `max_depth`). Sitemap: robots
  entries + configured URLs, one-level index following
  (≤10 children), gzipped children supported (bounded
  decompression), DOCTYPE/ENTITY refused, transport byte-bound,
  2,000 stored entries/run (true totals + truncation counted in
  `crawl.discovery`). Auto mode probes `https://<host>/sitemap.xml`
  when neither robots nor config lists one. llms.txt: links only,
  `llms-full.txt` never fetched (skipped links counted),
  ≤500 KiB/≤500 links. Every candidate is classified
  (allowlist-out/disallowed/profile-excluded counted once);
  discovery failures degrade to seeds+BFS visibly in the
  manifest, never silently. Live outcomes: python sitemap lists
  7 pages (0 in-scope — BFS still does the work), MDN's gzipped
  index children parse (68k entries seen, capped), Cloudflare/
  Digital Agency/RFC sitemaps are large urlsets/indexes truncated
  at the cap with newest-first candidates fetched; Cloudflare
  llms.txt yielded 113 links.
- **Conditional GET**: per-page `etag`/`last_modified` (+ stored
  in-scope outlinks ≤50/page, URLs only) persisted in
  `_state/conditional.json`, aliased by fetched/final/canonical
  keys, written only on gate-pass snapshots and pruned to kept
  pages. 304 ⇒ `not_modified` accounting, no extraction, prior
  records retained (`retained_not_modified_*`), pending-gone
  strike cleared, stored outlinks re-seed BFS (a 304 has no links
  of its own — without this, conditional pages would starve their
  subtree). Fetchers gained an optional `headers` kwarg threaded
  through `RealFetcher`/`RateLimitedFetcher` via signature
  inspection, so plain test fakes keep working. Hosts that send
  no validators (Cloudflare docs: no ETag/Last-Modified on
  pages) simply never store entries — conditional GET is a no-op
  there, verified live.
- **Extraction profiles**: simple selectors only (`tag`, `.class`,
  `#id`, `tag.class`, `tag#id` — implemented in `extract.py`, no
  CSS engine dependency); `content_selectors` restrict extraction
  only when a selector actually matches the page (else whole-
  document fallback, P0 behaviour). Plus `exclude_selectors`/
  `exclude_roles`/`exclude_class_tokens`, `table_mode`
  (`text`|`skip`), `snippet_strategy_order`, per-source
  `snippet_max_chars`. Live finding fixed en route: MDN's current
  layout container `layout__2-sidebars-inline` was being skipped
  by the P0 substring class-marker test ("sidebar" ⊂
  "sidebars-inline"), dropping the entire main content (a crawl
  fetched only the 4 seeds). Marker matching is now
  token-boundary (exact / suffix-segment / leading-segment),
  regression-tested; Sphinx `sphinxsidebar` behaviour unchanged.
- **Search diversification (P1)**: result lists collapse to one
  section per page (FTS over-fetches ×10 for backfill). Without
  it, section-level flooding measurably hurt recall as the
  sitemap-grown snapshot added long pages (MDN Cascade layers;
  RFC `/info/rfc*` title-token near-ties). With it, recall@5
  holds at 30/37 ≈ 0.81 on the grown 9,137-record snapshot
  (same score as P0's 4,241-record snapshot) — composition of
  misses changed (weak-references and WebSocket-RFC now hit;
  CSS-cascade and JSON-RFC miss on near-tied BM25 scores).
- **Distribution/Pages**: `distribution.base_url` is now GitHub
  Pages, `mirrors[]` = [Pages, raw]. Builder resolution:
  `VERTICAL_INDEX_BASE_URL` env → allowlist → built-in (reader
  order documented in SCHEMA.md; the MCP reader itself is still
  a separate, not-yet-created repository). `.github/workflows/
  pages.yml` (push main + workflow_dispatch) publishes
  `catalog.json` + `sources/**` + `schema/**` via
  configure-pages (enablement on) / upload-pages-artifact /
  deploy-pages, all pinned to full SHAs (verified by
  `git ls-remote` against the upstream tags). `crawl.yml` is
  likewise SHA-pinned on `ubuntu-24.04` with job-scoped
  `contents: write` (+ `actions: write` to dispatch pages.yml
  after its own GITHUB_TOKEN pushes, which cannot trigger push
  workflows). One pre-existing YAML fix: a step name containing
  `: ` is now quoted so strict parsers accept the file.
- **Live-crawl consequence (retention union)**: per-run page caps
  are unchanged, but sitemap-newest candidates plus retained
  prior pages grew the published snapshot (312 → 658 pages,
  4,241 → 9,137 sections; tracked repo ~3.6 MB incl. ~0.9 MB
  conditional state). This is the P0 retention model working as
  designed across a discovery-order change; flags for operators:
  MDN `/info/`-style obscure pages can enter via sitemap
  freshness ordering, and BFS-only sources (python) keep
  expanding coverage run over run until the attempts cap binds.
  No P2 items (embedding/R2/zstd/PDF) were touched.

## Parallel crawling + Actions matrix (2026-12-31)

Crawling now parallelises across sources/hosts at two levels while
every P0/P1 invariant (robots fail-closed, allowlist/path prefixes,
≥1 req/s/host, `Retry-After`/cooldown, 401/403/429/CAPTCHA stop,
retention + two-strike, shrink gate, PII, minimal/mosaic budgets)
is preserved. No schema/profile/data change: `profile_id`s,
manifests and shards are byte-identical to the serial crawler for
the same fetched data (verified by `validate` 0/0 and a
deterministic double-`build` hash check on an unchanged tree).

- **Local workers**: `crawler.py crawl --workers N` (else
  `$VERTICAL_INDEX_CRAWL_WORKERS`, else `min(#selected, 8)`;
  `--workers 1` = serial). Workers are a runtime knob only — never
  in the effective profile, so schema v2/`profile_id` cannot move.
  `cmd_crawl` is two-phase: phase 1 (`crawl_selected_sources`)
  runs `crawl_source` per source on a `ThreadPoolExecutor`, each
  worker with its own fetcher/clock and deep-copied read-only
  hosts/conditional snapshots, writing nothing; phase 2 (main
  thread, **source-id order**) does host-health updates, retention,
  cleaning/migration, the shrink gate, shard/manifest writes and
  all `_state` merges — single-writer, after the join. One run
  timestamp drives every clock/manifest/`_state` timestamp (per-source
  deterministic clocks start at it), so completion order and worker
  count cannot leak into any output byte. A source that raises is
  captured in its outcome (traceback printed in merge order, exit
  3, other sources continue); host stops stay per-source.
  `KeyboardInterrupt` cancels pending futures, waits for nobody,
  writes nothing, exit 130.
- **Shared rate limiter**: `RateLimitedFetcher` is now optionally
  backed by one `_HostRateState` shared by all workers in a run.
  Slots are *reserved* under a lock (sleep happens outside it, so
  other hosts never block) and the per-host delay ratchets to the
  max of every worker's profile delay and robots `Crawl-delay`;
  a per-host in-flight lock keeps ≤1 simultaneous fetch/host
  (DESIGN §4.3) even when sources share a host. Serial behaviour
  without a shared state is unchanged.
- **Actions matrix** (`.github/workflows/crawl.yml`): `prepare`
  (tests + `scripts/prepare_matrix.py` dynamic matrix; ≤20 groups,
  host-sharing sources grouped, >20 chunks whole components;
  today 5 sources/5 hosts = 5 jobs) → `crawl` matrix
  (`fail-fast: false`, `max-parallel: 20`, `ubuntu-24.04`, 45 min
  job timeout, `--workers 8` clamped to the group; uploads the
  summary JSON, per-source manifest/shards and `_state` slices,
  7-day retention, no secrets) → `merge` (single job:
  `scripts/merge_crawl_artifacts.py` single-writer merge in
  artifact/source-id order → deterministic `build` → `validate`
  → search smoke → commit). The index commits **only when every
  selected source succeeded** (per-source shrink gate already ran
  in its crawl job); partial failure persists merged `_state`
  only, keeps failed sources' base snapshots, fails the run, and
  dispatches Pages at most once after an actual push. Pushes
  rebase onto a possibly-advanced `main` or fail cleanly.
  Schedule, concurrency group and dispatch inputs unchanged;
  merge is a pure function of allowlist + artifacts, so re-runs
  are idempotent. Known gap: a crawl job killed before its
  artifact upload (e.g. job timeout) counts as a missing source —
  its health is not persisted that run (next run retries it);
  within-source fetching remains sequential by design.
- **Tests** (`tests/test_parallel_crawl.py`, 24 new): worker
  resolution (CLI > env > default, clamping, validation); shared
  limiter spacing/in-flight/cross-host parallelism with timed
  fakes; wall-time proof (4 sources × 0.2 s fake fetches: serial
  ~1.6 s vs parallel ~0.4 s) with byte-identical
  records/accounting between workers 1 and N; source
  error/stop isolation; per-host 429 `Retry-After` cooldown and
  robots fail-closed in parallel; `cmd_crawl` tree byte-identity
  (workers 1 vs 3 vs env) including `_state`; source-error and
  `KeyboardInterrupt` command behaviour; matrix grouping/filter/
  chunking; artifact merge (gate-failed source keeps its snapshot
  but its health/strikes merge); workflow YAML structure. The
  workflow's assemble/merge/build/validate steps were also
  simulated locally end-to-end on a temp copy with a fake fetcher.

## 2026-12-31 design revision (docs only — proposed, not implemented)

DESIGN §11 records the user-approved direction approved 2026-12-31.
No code, schema file, or data changed with that revision. For a
future implementer, the deltas against the code described above are:

- **Opt-out policy C (DESIGN §11.1) replaces "license-unknown →
  excluded"**: sources with `license_status=unknown` may auto-publish
  when machine signals allow; `rel=license`/CC/SPDX/known terms, if
  detected, are recorded as `license_status=declared` with URL +
  attribution (ranking preference only, never a gate) and attribution
  + source URL are always returned. Current code still requires a
  manual allowlist `license` object per source — the v3
  representation is sketched in SCHEMA.md and does not exist yet.
- **Hard blocks to add**: `max-snippet:N` (effective cap
  `min(240, N)`, `0` ≈ `nosnippet` — today the token is parsed but
  unenforced), best-effort TDM/AI opt-out signals where detectable
  (describe/credit them cautiously; absence proves nothing), and
  login-wall/paywall detection beyond today's 401/403/CAPTCHA stop
  conditions. Robots fail-closed and
  `noindex`/`noarchive`/`nosnippet`/`none` handling already exist.
  Signal evidence (robots hash/verdict/`fetched_at`, meta-robots and
  `X-Robots-Tag` strings, license links, canonical/final URLs) must be
  recorded in manifest/candidate metadata — never raw HTML.
- **Mosaic budget (new)**: per-section ≤240 is not enough — many
  sections of one page approximate its text. Proposed profile params
  `page_snippet_budget_chars` (default/hard max 2400) and
  `max_sections_per_page` (default/hard max 24), deterministic
  document-order enforcement, new `page_snippet_budget_exceeded`
  skip accounting in the manifest, enforced also in trial crawls.
  The current snapshot does **not** satisfy these defaults (measured
  2026-12-31 over the published shards: 794 pages, median 7
  sections/page but p90 25 / max 329; total snippet chars per page
  median 860 but p90 3515 / max 52267), so applying the caps needs a
  ranking-impact measurement (37-query eval) first. The caps exist
  to support ranking only — content comes from `read` (below).
- **Auto-discovery 3 layers (DESIGN §11.2)**: prospecting (outbound
  links, sitemap/llms.txt, curated frontier lists, query misses,
  transitional free search signals — no paid APIs), capped trial
  (proposed ≤20 pages/source, ephemeral/non-catalog, nothing
  committed as shards), auto-promotion/demotion, weekly/trial/new-
  source quotas, plus growth monitoring and automatic scale-out
  near Workers physical limits + quality-only pruning (pre-S1
  check below; no size caps or size-based promotion stops).
  GitHub-side
  infra (Actions compute/time, trial counts, repo/Pages/Releases/
  artifacts storage) is assumed effectively unlimited for design
  — monitored at most, never a design cap; Cloudflare use is
  Workers-only (no R2/D1/KV/Durable Objects, no runtime
  Pages/raw shard fetch).
  Candidate cards would live in `_state/candidates.json` (metadata
  only; schema v3 proposal in SCHEMA.md). Reuse the crawl workflow
  and/or add CLI subcommands (`discover`/`trial`/`promote` are
  working names only); no new daemon/timer, stdlib-only, and the
  deterministic-build invariants must hold for candidate processing
  too. License-unknown alone must not quarantine a candidate.
- **Layer separation (DESIGN §11.2.5)**: the index is a
  discovery/ranking layer (URL/title/headings/snippet/metadata);
  actual content is obtained only by the MCP `read` tool's live
  fetch/extract at query time. `read` must respect
  robots/signals/rate/size/timeout limits, return fetched text as
  untrusted quoted data, and never cache full text in this repo
  (local TTL cache only). The thin MCP reader remains a separate,
  not-yet-created repository (see Distribution/Pages note above);
  its future `search`/`read`-compatible shapes are proposed in
  DESIGN §11.3.3 — verify the exact search-mcp contract before
  claiming compatibility.
- **search-mcp replacement (DESIGN §11.3)**: north star only.
  search-mcp stays as floor/fallback during transition; replacement
  requires a fixed broad benchmark (real broad research queries:
  work/制度， home infra, shopping, non-tech, JP/EN, plus the
  existing 24/37 sets) where vertical-index ≥ search-mcp for 2–3
  consecutive healthy cycles, measuring **search retrieval
  (snippet-level top-1/top-5 primary-source, zero rate, freshness,
  latency) and `read` success/freshness/latency separately**.
- **Scoring/ranking (proposed, DESIGN §11.3.5)**: keyword relevance
  is the primary component. Current code is a single field-weighted
  BM25 (title 10 / heading 8 / heading_path 5 / snippet 1) with
  AND→OR + LIKE fallback and one-section-per-page collapse — there
  is no reranker, no intent profiles, and `search_eval.py` reports
  recall@k (candidate inclusion within top-k), **not** rank
  position. The proposed design keeps that as the recall stage
  (top-N ≈50–100 via FTS5 trigram/BM25F + token/URL-title match,
  CJK/short-query LIKE preserved) and adds a deterministic,
  explainable rerank: IDF-weighted fielded term scoring (no body is
  stored, so heading/title matches are the primary signal and
  snippet matches are weaker), TF saturation/length normalisation,
  query-coverage and proximity/phrase as separate components,
  exact/whole-word vs substring quality, early-position boost,
  page-type and language match, domain diversity caps and
  near-duplicate demotion — with official/declared-source and
  freshness boosts kept small, secondary, and visible. The score
  must stay decomposable (BM25 + title/heading boost + coverage +
  proximity + official/declared boost + freshness tie-breaker, plus
  per-term matched/missing fields) and returned/logged in the
  eval/debug view; weights are tuned on the development split of
  the broad benchmark and verified on held-out queries, measuring
  top-1/top-5, MRR and nDCG@10 on ranked results per intent/
  language bucket. Japanese tokenization (trigram vs bigram vs
  `Intl.Segmenter` word granularity, plus variant/abbreviation/
  formal-name expansion in a planner) must be evaluated
  explicitly; snippet-only recall ceilings are measured by miss
  classification rather than hidden. Optional semantic rerank is
  deferred until the lexical+planner design plateaus on held-out
  data. None of this exists in code yet.
- **Free Cloudflare Worker constraint (proposed, DESIGN §11.3.6)**:
  a remote MCP/HTTP reader must fit the Workers **Free** plan —
  as verified 2026-12-31 against the official docs: 10 ms CPU per
  invocation, 128 MB per isolate, 64 MiB uncompressed bundle,
  Workers Static Assets (20,000 files/version, 25 MiB/file),
  50 subrequests/request, 100k requests/day (re-verify at
  implementation). **Cloudflare dependence is Workers only**: R2,
  D1, Workers KV, and Durable Objects are out of scope and must
  not be assumed (D1 FTS5 comparison removed); runtime fetching
  of shards from GitHub Pages/raw is **not assumed** either (only
  a future explicit user decision, DESIGN R14). The design rule
  is heavy build-time precompute in the stdlib crawler
  (tokenization, IDF, field features, compact `.sbin`
  postings/shards) and light query-time work in the Worker (query
  normalization/light tokenization, reading only needed `.sbin`
  bytes from its own bundle/Static Assets with sha verification,
  rerank over a capped 30–50 candidates). The Worker reader
  (`.sbin` + thin JS core) is the **primary P0 deliverable and
  gate from the start**; the local Node `node:sqlite` FTS5 reader
  is evaluation/reference or separate local use only, never the
  P0 gate. Auto-discovery will grow the index, so the design
  never assumes the whole index is loaded per request: a small
  global router/registry (sources/categories/domains/language/
  trust + term→shard routing/bloom) selects ≤3 chunks (~2 MB,
  single-digit subrequests — proposed caps) of partitioned
  1–2 MiB shards (split by term blocks when larger), and weak
  coverage returns a coverage signal for fallback (search-mcp in
  transition, query-driven discovery, or the local reader). The
  current index (~2.3 MB gz / ~12.5 MB uncompressed, measured
  2026-12-31) fits those limits easily in total; a larger one is
  handled by shard splitting / multiple Workers / hot-subset +
  local-reader fallback, never paid plans. Growth KPIs come
  first (total pages/sections, coverage, zero-rate improvement,
  freshness/quality); scale illustrations (~250 MiB at ~20k
  pages/200k sections, ~1 GiB at ~100k/1M, ~10 GiB at ~1M/10M)
  are **planning references, not caps or goals** — growth is
  unbounded by design, with totals/per-host/per-category shares
  recorded as monitoring telemetry only (no stop/threshold gate).
  Near Workers physical limits (files per Worker, per-worker
  asset volume, Worker count, CPU budgets) the build/deploy
  pipeline automatically re-shards and splits across more asset
  files/Workers/routes; promotions are not size-gated.
  Pruning/demotion is quality/rights/freshness only, plus
  trial/quarantine expiry as operational cleanup of unpromoted
  candidates (14 d / 30 d, re-probe allowed — not a growth cap) —
  never removal because something is large, and healthy
  high-value actives are not removed for size. **Pre-S1 check:**
  scale-out + quality pruning implemented and tested at simulated
  10x/100x growth verifying expansion happens automatically and
  no size-based promotion stop occurs (proposed parameters in
  DESIGN §11.2.4 / SCHEMA growth monitoring, to ratify). A plain
  Worker has no working local SQLite/FTS5 (`node:sqlite` is a stub
  in the checked docs). Shard format/query runtime are **custom
  by default** (`.sbin`-style compact binary tailored to this
  snippet-only index, GA-side unlimited precompute, Free Worker
  queries), specified briefly and deterministically with zero/low
  runtime dependencies; existing libraries/formats (MiniSearch/
  FlexSearch, FlatBuffers/Arrow/CBOR, WASM SQLite, JSON chunks)
  are optional sanity references only — never a P0 gate or an
  adoption requirement, though public ideas/math (BM25,
  front-coding, varint) may be reused without adopting code. Today's local search (Python `sqlite3` FTS5 in
  `crawler.py search`, and the planned local Node reader) is
  **not** evidence of Worker performance: adoption requires
  benchmarks in workerd locally (with real bundle/asset loading)
  and on a real Free Worker deployment, against pre-set pass/fail
  budgets (warm/cold p50/p95/p99, CPU ms, memory, startup time,
  asset bytes read/chunk count, subrequests, candidate count).
  If it does not fit, shard more / precompute more / cap
  candidates harder — no paid-plan fallback. `read`'s live HTML
  extraction also counts against these budgets and may need a
  separate measured path (DESIGN §11.3.6, R13–R15). Nothing
  Worker-related exists in code today.
- **Takedown limits (TAKEDOWN.md)**: we guarantee removal from the
  current published version and best-effort history rewrite only —
  copies already fetched/cloned/forked/cached cannot be recalled,
  and rightsholders may file a GitHub DMCA directly (repo-level
  action). Issue-driven takedown is best-effort; no global-deletion
  promise. The public issue template is
  `.github/ISSUE_TEMPLATE/takedown.yml`.

## S1 auto-discovery (2027-01-01, prospecting → trial → promotion)

`scripts/prospect.py` is the whole S1 slice (stdlib only, no new
service/timer/dependency). Published data stays **schema v2**:
records, catalog, manifests and every `profile_id` are
byte-unchanged by this work; the only new data files are
operational (`_state/candidates.json`, `config/frontiers.json`).
Decisions and deliberate deviations from the DESIGN §11 sketch:

- **Candidate file version**: `_state/candidates.json` uses its
  own `schema_version: 1` (like `hosts.json`), not the sketched
  v3 — v-numbers there are independent of published schema.
  Cards are sorted by host (= `candidate_id`), keys sorted;
  a fixed `--now` + fixed inputs reproduce identical bytes
  (tested), including idempotent re-discovery.
- **Outbound evidence without a second crawl**: the crawler
  already counted/recorded external links; S1 adds
  `external_outlinks` (distinct origin→target URL pairs) to the
  crawl result/summary only. Counts/accounting/manifests are
  unchanged, and the matrix workflow carries the pairs through
  the existing `result.json` artifact to the merge job, where
  discovery runs (single writer). `discover` also reads the
  older persisted evidence (manifest `allowlist_out` items,
  conditional links) so it works on pre-S1 trees. Stored
  conditional links remain in-scope-only (unchanged); they
  mostly re-observe active hosts.
- **Trial = real crawl, zero publication**:
  `crawler.crawl_source` runs with a synthetic trial config
  (host-wide scope, sitemap/llms off, depth 2, ≤20 pages by
  default, hard single-trial bound 30, ≥1 req/s/host via the
  shared limiter) and its records are dropped in memory after
  quality scoring. Nothing trial-shaped reaches
  catalog/manifests/shards (tested by tree-hash comparison).
  The signal probe (robots + one seed page) runs first and its
  robots result is handed to the trial as the cached entry, so
  robots is fetched once per trial; the seed page itself is
  fetched twice (probe + trial) — accepted for signal evidence.
- **`max-snippet` now enforced in the main crawl** (was a
  no-op token): effective cap `min(profile, declared, 240)`,
  `0` ⇒ `nosnippet` skip, `-1` ⇒ unlimited, conflicts take the
  minimum. This is the one behavioural change to existing
  sources on their *next* crawl; stored snapshots are untouched.
- **Mosaic budget is trial-only in S1.** Applying
  2400 chars/24 sections to published sources needs the
  ranking-impact measurement (37-query eval) and — if done via
  the effective profile — would change every `profile_id`.
  Trial cards record would-drop counts/ratios instead, and a
  candidate whose pages mostly overrun is quarantined.
- **Near-duplicate = SimHash** (char-5-gram, Hamming ≤3) over
  the title/headings/snippet surrogate of each page, plus exact
  `page_hash` matches, vs fingerprints rebuilt from the
  published records at trial time. No new stored fingerprints.
- **License handling (policy C)**: detection = `rel=license`
  links from the probe (CC/SPDX id sniffed from the URL, else
  `declared-license`), or a curated frontier `license_hint`.
  Unknown never blocks promotion; the generated v2 entry uses
  `license.id="unknown"`, `url=`first seed,
  `attribution=`host fallback — the card retains
  `license_status` and the detected links. Declared only adds
  +0.05 to the pre-trial ordering score.
- **Promotion/demotion bounds**: the gate checks signals,
  quality thresholds, expiry, removals and duplicates only —
  no size/count/period caps anywhere (growth-first per
  DESIGN §11.2.4; a 25-candidate promotion test pins this).
  Promotion writes plain v2 entries (existing entries'
  content untouched) + `source.json` mirrors; data arrives at
  the next crawl. Demote only ever removes *auto-promoted*
  entries (removals always; signal blocks only when a fetcher
  is supplied and blocks are definitive — transient
  `robots_unavailable` never demotes); deleting files/history
  stays with TAKEDOWN.md. Manual sources cannot be demoted
  by this tool.
- **Workflow**: originally three opt-in `workflow_dispatch` inputs
  (`discover` / `trial_candidates` / `promote_candidates`, all
  default false) in the merge job after validate; the commit step
  also stages `config/` (allowlist changes from promotion).
  Superseded by the recurring schedule below (2027-01-01 follow-up).
- **Privacy guards**: non-public hosts (loopback/private/
  reserved/`.local`) are refused as frontier entries and as
  observation targets; query-miss files contribute URLs only
  (query text is never read into a card); stored URLs are
  PII-redacted; cards reject the record forbidden fields plus
  `snippet` in `validate`. TDM detection covers only the
  explicitly named headers in `prospect.TDM_HEADER_NAMES`
  (best-effort per DESIGN R3; absence proves nothing).
- **Tests**: `tests/test_prospecting.py` (24 new; suite now
  158 Python + 11 Node) covers frontier validation, dedupe/
  backfill, outbound sources, query-miss privacy, removals
  guard, determinism, trial caps, robots fail-closed,
  noindex/login/TDM blocks, low-quality/mosaic/
  near-duplicate quarantine, no-body/PII persistence,
  no-index-tree-touch, max-snippet, external-outlink
  collection, promote dry-run/apply/idempotence, expiry
  (14 d/30 d), demote, cap-free growth, and the
  `crawler.validate` candidates gate.

## Recurring auto-discovery + broad outbound frontier (2027-01-01 follow-up)

The one-off S1 cycle is now a **recurring, self-feeding** loop on
the existing weekly crawl (no new timer/daemon/service, stdlib
only, published schema still v2):

- **Schedule**: every scheduled run (Mon 03:00 UTC) now runs, in
  the single-writer merge job after the crawl merge + validate
  gates: `discover --artifacts artifacts --auto-candidates`
  (fresh outbound evidence from the crawl that just merged) →
  `expire` → `trial --all-eligible --batch N --max-pages 20` →
  `promote --apply` (+ rebuild/validate). Manual dispatch keeps
  explicit inputs (`discover`/`trial_candidates`/
  `promote_candidates` default false, plus `auto_discovery` for
  the scheduled-style bundle and `trial_batch` to override the
  batch size). Order note: the run's own crawl matrix is planned
  before promotion exists, so newly promoted sources are crawled
  by an immediate **follow-up dispatch** of the same workflow
  (sources = new ids only, all auto-discovery inputs false, so
  no recursion) after the promotion commit -- same-day
  publication without restructuring the matrix/prepare flow.
- **Fail-safe**: the prospect step is `continue-on-error` with a
  backup of `config/allowlist.json`, `_state/candidates.json`
  and `catalog.json` (plus a pre-prospect untracked-sources
  list) taken first. On any prospect failure a revert step
  restores those files, removes only newly created untracked
  source dirs, rebuilds + revalidates, and warns -- the crawl
  index commit then proceeds from the merged crawl exactly as
  before. A prospect failure can thus never corrupt or block
  index data/health; it is reported, not silent.
- **Unbounded queue, no category exclusion**: `discover` persists
  **every** discovered public host (frontier, seed-list, outbound
  links, query-miss URLs). Outbound-only cards get an inferred
  seed + prefix (`infer_auto_seed` link-cluster rule, SCHEMA.md)
  as `auto_candidate` observations -- S1's "do not persist
  outbound-only cards" workaround and the `--no-outbound`
  live-cycle stance are retired for the scheduled path.
  Platform/social/CDN/login-style hosts are ordering-deprioritised
  (-0.25 in `_priority_components`), never dropped; safety
  refusals remain non-public hosts, non-http(s) targets and
  `removals.json` (permanent `rejected`). Self-links (origin
  host == target host, mostly stored conditional links of active
  sources) are skipped as evidence -- they otherwise bloat active
  cards (measured: persisted pool drops from ~3.7 MB to ~0.65 MB
  of candidates JSON on the 2027-01-01 tree).
- **Batch + priority + retry**: `select_trial_batch` orders the
  queue by prospect priority (curated/operator seeds, repeated
  distinct-origin/source inlinks, frequency, https targets,
  small docs-like/institutional bonuses, capped age bonus so
  long-queued hosts rise) then host, and trials at most
  `--batch` hosts this run (default settings
  `trial_batch_size=5`; an operational throughput bound, **not**
  a corpus/candidate/promotion cap -- remainder reported
  `deferred`). Quarantined hosts become eligible again after
  their 30 d expiry, expired trials after 14 d, qualifying
  trials are skipped (awaiting promotion), and hosts
  paused/in-cooldown in `_state/hosts.json` are skipped --
  cooldowns are honoured, never force-unpaused by the selector.
  `--max-seconds` additionally bounds wall-clock trial starts
  in one CLI run. Throughput honesty: one trial is ≤20 pages at
  1 req/s/host (tens of seconds to minutes/host), so the default
  batch of 5 drains low-frequency hosts slowly at weekly
  cadence; raising the batch (within the 45 min merge job) is
  the intended scaling knob -- the queue is never capped, it
  accumulates by design.
- **Seed lists**: `--seed-list` accepts a text file (one
  URL/domain per line, `#` comments, bare domains → https) or
  JSON (`urls`/`seeds`); entries become `seed_list` cards. This
  is the $0 extensible seam for public lists (e.g. an operator-
  supplied Tranco extract); prospecting never fetches a
  third-party list itself (source terms, daily churn and queue
  scale are operator decisions, and a fetched top-1M list would
  create cards far faster than any sane weekly batch drains).
- **Tests**: `TestBroadAutoDiscovery` (8 new) + workflow-structure
  assertions cover all-host persistence with auto seeds,
  self-link skipping, prefix/http-upgrade inference, seed-list
  txt/json + private refusal, priority ordering without
  exclusion (platform host reachable in a large batch),
  selector skip/retry/cooldown/defer semantics, CLI
  `--batch`/`--max-seconds` with a fake fetcher, and repeated
  discover determinism with outbound evidence.
- **Live verification (2027-01-01)**: dispatch run
  `53162647549` (`auto_discovery=true`, `trial_batch=5`, all
  sources except kubernetes-io — its `_state` cooldown until
  2027-01-01T19:10:54Z was honoured, not force-unpaused)
  succeeded end-to-end: discover persisted **464 candidate
  cards** (450 auto-seeded; 445 queued `candidate` after the
  cycle), trialed 5 broadly discovered hosts — promoted
  `developer.chrome.com` (qualify 0.9899, 20/20 pages) and
  `peps.python.org` (qualify 0.9462, 20/20); quarantined
  `datatracker.ietf.org` (`captcha_challenge`), `npmjs.com`
  (`robots_unavailable`, fail-closed), `pkg.go.dev`
  (`low_extractable_pages`, 2/2 fetched) — and committed
  `3050414`. The automatic follow-up dispatch `53163279893`
  exposed the recurring form of S1's golden-test trap (its
  prepare tests pinned the exact allowlist id set, so any
  auto-promotion broke the next crawl); fixed in `9f77c9f`
  (pinned ids keep exact profiles, extra ids must be
  auto-promoted cards with the generated profile). The manually
  re-dispatched follow-up `53163398870` then succeeded
  (`ad20691`): developer-chrome-com 70 docs/1,053 sections and
  peps-python-org 70 docs/1,166 sections published (catalog:
  13 sources, 1,585 docs, 19,172 sections; kubernetes-io remains
  promoted-but-unpublished until its first post-cooldown crawl).
  Full suite (172 tests), `validate` 0 errors/0 warnings and
  double-build determinism pass on the merged tree. Note the
  trial batch was bound by the merge job's own evidence ordering
  (fresh artifact origins), and at the default batch of 5/week
  the 445-host queue drains slowly — raising `trial_batch` is
  the scaling knob, by design.
- Quality gates are unchanged: hard signals (robots/noindex/noarchive/nosnippet/
  max-snippet:0/TDM/login/paywall/CAPTCHA/401/403/429) and the
  trial quality thresholds (extractable/snippet/heading ratios,
  near-duplicate, mosaic drop, score) quarantine with reason
  codes; `license_status=unknown` never blocks (policy C).

## Web search test UI (Pages, client-side prototype)

- **What it is**: `web/` (index.html/app.mjs/core.mjs/style.css) is a
  static, dependency-free search page served at `/search/` by the
  existing Pages workflow. All searching happens in the visitor's
  browser; there is no server-side search endpoint and nothing here
  is the production MCP/Worker reader. It exists so a human can open
  a URL, try queries, and inspect *why* results rank as they do.
- **Index build**: `scripts/build_web_index.py` (stdlib) reads
  `catalog.json` → `sources/*/versions/current/docs.jsonl.gz`
  (manifest-listed `.jsonl.gz` files as fallback) and emits per-source
  compact shards + `meta.json` into the Pages artifact only
  (`_site/search/`, gitignored, never committed). Only whitelisted
  public fields survive (url/title/heading/heading_path/snippet ≤240/
  lang/version, with license + profile_id hoisted to shard level);
  `hash`/`page_hash` and any full-text-shaped field are dropped or
  rejected. The compact encoding (omitted heading when it equals the
  last heading_path element, `hpt` tail when heading_path[0] is the
  title) is reconstructed by `normalizeRecord` in `web/core.mjs` and
  round-trip-tested against the published records. Build is
  deterministic (sorted sources/versions, fixed key order, no
  embedded timestamps/paths).
- **Scorer prototype (DESIGN §11.3.5)**: `web/core.mjs` builds an
  in-memory inverted index at load (whole words + camelCase parts,
  Latin trigrams for identifier/substring recall, CJK
  unigrams/bigrams/trigrams; 1–2 char Latin queries fall back to a
  substring scan), then reranks deterministically: NFKC+lowercase
  tokenization, IDF, field weights title > heading > heading_path >
  URL path > snippet, whole-word vs substring vs CJK exact-substring
  quality, TF saturation, independent coverage² bonus, longest
  contiguous phrase bonus (space-joined and CJK-joined forms),
  proximity bonus, small position bonus, and a capped 0.1
  official/declared-license bonus. Results collapse to one section
  per page by default. Every result carries a structured breakdown
  (matched/missing terms, per-field match type/tf/contribution,
  bonuses, components summing to the total) rendered as a collapsible
  card section; query timing, candidate/matching counts, example
  queries, recent-query history, and a Copy-results-JSON action are
  in the UI for eval use. `core.mjs` is importable in Node
  (`web/core.test.mjs`, no deps).
- **Scale/limits**: at the 2026-12-31 snapshot (10,392 records /
  794 pages) shards total ≈4.7 MB uncompressed (≈1.1 MB gzip) and
  the browser builds the whole index in memory (measured Node build
  ≈3 s and worst sampled multi-term queries ≈0.25 s on the slow CI
  VM; typical laptops are faster). That fits today but not unbounded
  growth: a much larger corpus needs lazy/partitioned shard loading
  in the browser or the planned partitioned-shard reader — the
  query-time CPU limits discussed in §11.3.6 apply to that future
  reader, not to this client-side page, so this prototype optimises
  for quality/explainability rather than a millisecond budget.
  Search recall is
  capped by the metadata-only fields, as documented in §11.3.5.
- **Not changed**: crawler, schema, published shards/manifests/
  catalog, crawl workflow, and the deterministic `build`/`validate`
  gates are untouched by the web UI; `crawler.py validate` and the
  Python suite (now including `tests/test_web_index.py`) remain the
  gates, with the Node core tests run as part of that suite when
  Node is present.
