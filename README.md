# vertical-index

Public vertical index for selected documentation sources: an allowlist-only,
robots-compliant crawler that stores **index records only** — URL, title,
heading path, a short snippet (≤240 chars), and metadata per section — never
full page text. A thin reader (a separate repository, `vertical-index-mcp`,
not part of this PoC) can search these records and fetch the original page
on demand.

**Direction (2026-12-31, user-approved, *proposed — not implemented*):**
automated exploration becomes the premise and eventually replacing
search-mcp (open-web search) is the north star (DESIGN §11, stages
S1–S3; S0 below is what exists today). Under the approved opt-out
policy, machine-verifiable signals (robots, `noindex`/`noarchive`/
`nosnippet`, stricter `max-snippet`, detectable TDM/AI opt-outs,
login/paywalls) are authoritative hard blocks; otherwise
auto-publication is allowed — including `license_status=unknown`,
with attribution + source URL always recorded and problems handled
via public issue/takedown. The index stays a **discovery/ranking
layer** (URL/title/headings/snippet/metadata only); actual content
is obtained solely by the MCP `read` tool's live fetch at query
time, never stored here. search-mcp remains the floor/fallback
until a broad benchmark shows vertical-index ≥ search-mcp for 2–3
consecutive healthy cycles (search retrieval and `read`
success/freshness measured separately). The key risk in that
replacement is keyword relevance scoring/ranking — the proposed
two-stage design (FTS recall → deterministic, explainable keyword
rerank with coverage/proximity components and only small
official/declared/freshness tie-breakers) is in DESIGN §11.3.5;
today's search is field-weighted BM25 with one-section-per-page
collapse, and the local eval reports recall@k, not rank position.
The remote reader additionally must fit the **Cloudflare Workers
Free** plan — Workers-only on the Cloudflare side (no
R2/D1/KV/Durable Objects, no runtime Pages/raw shard fetch),
heavy build-time precompute into partitioned compact `.sbin`
shards (1–2 MiB target, global router, ≤3 chunks/~2 MB per query)
bundled in the Worker / shipped as Static Assets across one or
more Workers, light query-time; 10 ms CPU / 128 MB / 64 MiB
bundle / Static Assets (20k files, 25 MiB/file) class limits,
verified 2026-12-31. GitHub-side infra (Actions, storage,
distribution, trial volume) is assumed effectively unlimited for
design — the Free Worker is the only hard constraint, so maximal
precomputation happens in GitHub Actions. The shard format and
query runtime are custom by default (`.sbin`-style purpose-built
binary + thin JS core, zero/low runtime deps); existing
libraries/formats are optional sanity references only, never a
P0 gate. The Worker reader is the primary P0 deliverable/gate;
the local Node FTS5 reader is evaluation/reference only.
Auto-discovery growth comes first (growth KPIs: total
pages/sections, coverage, zero-rate improvement, freshness/
quality) and is unbounded by design — no size caps and no
size-based promotion stops; scale figures are planning
references only, with totals/shares recorded as monitoring
telemetry, automatic scale-out near Workers physical limits,
and pruning for quality/rights/freshness only (never removal
for size; trial/quarantine expiry is cleanup of unpromoted
candidates, re-probe allowed). Scale-out + quality pruning
tested at simulated 10x/100x growth (expansion happens, no
size-based stop) is a pre-S1 check — proposed in
DESIGN §11.2.4/§11.3.6 (R13–R15) with a workerd-local +
real-Free-Worker benchmark gate before adoption; local FTS5
performance does not count as evidence for it.

Design: [`docs/DESIGN.md`](docs/DESIGN.md). Implementation notes and
deviations: [`docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md).
Schema: [`SCHEMA.md`](SCHEMA.md). Removal requests: [`TAKEDOWN.md`](TAKEDOWN.md).

## Quickstart

No third-party dependencies: Python 3.11+ standard library only.

```sh
python3 -m unittest discover -s tests          # no network
node --test web/core.test.mjs                  # client search-core tests (Node >= 20)
python3 scripts/crawler.py crawl --source python --limit-pages 20
python3 scripts/crawler.py crawl --workers 4   # host/source-parallel (default; see below)
python3 scripts/crawler.py validate            # CI gates (schema/robots/size/secrets/PII…)
python3 scripts/crawler.py search "Python asyncio" --limit 5
python3 scripts/crawler.py search "通知" --source digital-agency --lang ja
python3 scripts/search_eval.py                 # local search recall eval (37 queries)
```

Commands: `crawl` (fetch + extract + deterministic build; sources are
crawled in parallel by default — `--workers N` /
`$VERTICAL_INDEX_CRAWL_WORKERS`, `--workers 1` = serial; partial
crawls retain prior records and a shrink gate protects the published
snapshot — see below and SCHEMA.md), `build`/`index` (rebuild
shards/manifests/catalog from existing records, applying
`removals.json` and the PII/chrome cleaning pass), `validate`,
`search` (NFKC tokenized multi-term AND→OR FTS5 trigram with escaped
LIKE fallback for short/CJK queries; `--source/--lang/--version`
filters; see the search contract in SCHEMA.md), `heartbeat` (touch
`updated_at` timestamps; used by CI to avoid the 60-day
scheduled-workflow disable).

## Search test UI (GitHub Pages, client-side only)

**Live:** <https://toyfer.github.io/vertical-index/search/>
(try e.g. `Python asyncio event loop`, `RFC 9110 HTTP semantics`,
`AbortSignal`, `通知`, `マイナンバー 保険証`; query params `?q=&source=&lang=&topk=` are honoured).

This is an experimental, purely static test page — there is **no
server-side search** and it is not the production MCP/Worker reader.
The browser downloads `meta.json` plus per-source record shards
(generated at Pages deploy time by `scripts/build_web_index.py` from
`catalog.json` → `sources/*/versions/current/docs.jsonl.gz`, metadata
only — the same snippet ≤240 invariant, never full text), builds an
inverted index in memory (`web/core.mjs`, vanilla JS, no dependencies,
no build step), and searches locally. You get a search box with
source/language filters and top-K, one result per page, and a
collapsible per-result score breakdown (matched/missing terms,
per-field matches and contributions, coverage, phrase/proximity and
other bonuses, final score, plus client-side query timing). Example
queries, recent-query history, and a “Copy results JSON” button (for
feeding results into evals) are included. At the current scale
(10,392 records / 794 pages as of the 2026-12-31 snapshot) the shards
total ≈4.7 MB uncompressed JSON (≈1.1 MB gzip) and load in a few
seconds on a slow connection/CPU; per-source shards load on demand
when a source filter is preset/changed. Because the client side here
has ample time (no 10 ms-class runtime constraint), the prototype
prioritises ranking quality and explainability over latency: recall
from the inverted index (whole words, Latin trigrams, CJK
uni/bi/trigrams, substring fallback for 1–2 char queries), then the
deterministic field-weighted rerank sketched in DESIGN §11.3.5
(title > heading > heading_path > URL path > snippet, IDF, coverage,
phrase/proximity, whole-word vs substring, position and small
official/declared bonuses; `web/core.mjs` is importable in Node and
covered by `web/core.test.mjs`). Limits: only the published
title/headings/snippet fields are searchable (body-only terms cannot
match — that recall ceiling is inherent to the metadata-only index);
the whole index is downloaded, which stops fitting as the corpus
grows — larger snapshots need lazy/sharded loading or the planned
partitioned-shard Worker reader (DESIGN §11), not this page.

To run it locally: `python3 scripts/build_web_index.py --out _site/search`,
copy `web/index.html web/style.css web/core.mjs web/app.mjs` into
`_site/search/`, and serve `_site/` with any static file server
(e.g. `python3 -m http.server --directory _site`).

## Layout

```
catalog.json                 single entry point → sources → manifests → shards
config/allowlist.json        global profile defaults + per-source profile overrides (schema v2)
config/frontiers.json        S1 curated frontier seeds + prospecting/trial/promotion settings
sources/<id>/source.json     per-source mirror of its allowlist entry
sources/<id>/manifest.json   snapshot stats, files+sha256, diff, profile, discovery/retention accounting
sources/<id>/versions/current/docs.jsonl.gz   section records (id-sorted, gzip mtime=0)
_state/hosts.json            crawler operational state (fingerprints, health, robots cache summary)
_state/conditional.json      per-page ETag/Last-Modified validators + stored outlinks (URLs only)
_state/pending-gone.json     two-strike 404/410 confirmation strikes
_state/candidates.json       S1 auto-discovery candidate cards (metadata only, operational state)
removals.json                permanent removals (applied on every crawl/build)
schema/*.schema.json         JSON Schemas (v2) for record/catalog/manifest
scripts/crawler.py           crawl/build/validate/search CLI (host/source-parallel crawl)
scripts/prepare_matrix.py    CI: dynamic Actions matrix groups from the allowlist
scripts/merge_crawl_artifacts.py  CI: deterministic single-writer merge of crawl artifacts
scripts/discovery.py         sitemap (incl. gzipped/index) + llms.txt link parsing, stdlib XML
scripts/prospect.py          S1 auto-discovery CLI: discover / trial / promote / expire / demote (stdlib only)
scripts/extract.py           heading-section extraction + snippet generation
scripts/urlnorm.py           URL normalization (DESIGN §3.10)
scripts/robots9309.py        RFC 9309 robots parser
scripts/search_eval.py       local search-quality smoke eval
scripts/build_web_index.py   build Pages search-UI shards + meta.json (generated, uncommitted)
web/index.html               client-side search test UI (Pages /search/; vanilla JS, no deps)
web/core.mjs                 pure JS tokenizer/scorer (DESIGN §11.3.5 prototype, Node-importable)
web/app.mjs                  search UI logic (filters, breakdowns, history, JSON export)
web/core.test.mjs            Node tests for the JS core
.github/workflows/crawl.yml  weekly + manual crawl: prepare (tests+matrix) → per-source crawl matrix → merge/validate/commit, gated commit
.github/workflows/pages.yml  GitHub Pages deploy of catalog/sources/schema + search UI (primary distribution)
.github/ISSUE_TEMPLATE/takedown.yml  public takedown/correction request form
```

Distribution is abstracted and GitHub-Pages-first: all paths in
catalog/manifests are repo-relative and resolve against
`distribution.base_url` (`https://toyfer.github.io/vertical-index/`),
with `distribution.mirrors` listing the raw GitHub URL as fallback.
Readers resolve `VERTICAL_INDEX_BASE_URL` (env) → catalog
`distribution` → built-in defaults (see the reader contract in
SCHEMA.md). Switching mirrors needs no schema change. Note Pages
caches responses for ~10 minutes (raw GitHub content ~300 s), so
readers verify manifest/shard sha256 as documented there.

## Allowlist & licenses (PoC sources)

| source | hosts | license | attribution |
|---|---|---|---|
| python | docs.python.org | PSF-2.0 | Python Software Foundation |
| mdn | developer.mozilla.org | CC-BY-SA-2.5 | MDN contributors / Mozilla |
| cloudflare | developers.cloudflare.com | Cloudflare Website Terms (robots.txt `search=yes`) | Cloudflare, Inc. |
| digital-agency | digital.go.jp | JP Government Standard Terms | デジタル庁 (Digital Agency) |
| rfc | rfc-editor.org | IETF Trust Legal Provisions | IETF Trust / RFC Editor |

Currently only these hosts/path-prefixes are crawled. Since S1
(below), new entries can also be generated automatically under
the opt-out policy (DESIGN §11) by `scripts/prospect.py` — the
five manual sources above remain the published snapshot until a
promoted source's first crawl lands. Per-source `profile`
overrides (discovery/sitemap/llms.txt/depth, scope include/exclude,
budget, extraction selectors/table-mode/snippet, metadata) may only
**tighten** the global defaults in `config/allowlist.json` — unknown
keys are rejected, caps can only shrink, the rate can only slow, and
robots/noindex/noarchive/nosnippet, allowlist, license, removals and
PII rules cannot be overridden by a profile at all (see SCHEMA.md).
The effective profile is hashed into `profile_id`, recorded in every
manifest and record. Discovery prefers seeds, then sitemap
candidates (robots `Sitemap:` entries and/or configured URLs,
lastmod-descending, gzipped/index sitemaps supported, hard caps),
then llms.txt links (links only — `llms-full.txt` is never fetched),
with link BFS as fallback, all robots/allowlist-checked and counted.
Unchanged pages are revalidated with conditional GET
(ETag/Last-Modified from `_state/conditional.json`); a 304 is
accounted as `not_modified` and keeps the prior records.
Every page outcome is accounted in the manifest as `fetched`,
`not_modified`, `skipped`, or `failed` with a reason code —
nothing is silently dropped. Robots.txt failures are fail-closed
(`robots_unavailable`, ≤500 KiB, manual redirects capped at 5, cached
≤24 h); 401/403/429/CAPTCHA-like challenges stop the host, and a
`Retry-After` response sets the host cooldown. A page that was not
successfully fetched (transient failure, host stop/cooldown,
`--limit-pages` cap, or simply unseen) keeps its previously published
records; only policy outcomes (robots disallow, noindex/noarchive/
nosnippet, removals) remove records immediately, while a 404/410
removes them only after a second consecutive encounter (pending
strikes in `_state/pending-gone.json`, shown in each manifest's
always-present `retention` block), and an anomaly shrink gate
fails the run before anything destructive is written. No cookies, credentials, or page bodies are stored.

## Parallel crawling (local + Actions matrix)

Crawling is parallel **across sources/hosts** at two levels; fetching
*within* one source stays sequential (BFS order, robots cache,
budgets and stop rules are per-source serial logic).

- **Local:** `crawler.py crawl` runs one worker thread per source
  (`concurrent.futures.ThreadPoolExecutor`, stdlib only).
  `--workers N` wins, then `$VERTICAL_INDEX_CRAWL_WORKERS`, then the
  default `min(#selected sources, 8)`. `--workers 1` is the old
  serial crawl. It is a runtime knob only — it is **not** in the
  effective profile, so `profile_id`/schema v2 are unchanged.
  All workers share one thread-safe per-host rate limiter: fetch
  starts to the same host (and in-flight fetches) stay ≥ the
  profile/`Crawl-delay` spacing (≥1 req/s/host) no matter how many
  sources share a host, while different hosts proceed independently.
  Workers only fetch and compute in memory; retention, the shrink
  gate, shards/manifests and every `_state` merge then happen
  single-threaded in source-id order from one run timestamp, so
  manifests/shards/catalog/`_state` are byte-identical for
  `--workers 1` vs `--workers N` given the same fetched data
  (tested with a fake fetcher). One source failing or stopping its
  host never blocks the others; `Ctrl-C` aborts before anything is
  written (exit 130).
- **GitHub Actions (`.github/workflows/crawl.yml`):** a `prepare`
  job runs the unit tests and emits a dynamic matrix from
  `config/allowlist.json` (`scripts/prepare_matrix.py`): today the
  5 sources on 5 distinct hosts become 5 parallel crawl jobs
  (capped at 20 groups; sources sharing a host stay in one group,
  and >20 groups chunk whole host-components). Each crawl job runs
  the crawler for its group (`--workers 8`, clamped to the group)
  on its own runner (`ubuntu-24.04`, 45 min/job) and uploads a
  small artifact (summary JSON, per-source manifest/shards,
  `_state` slices — no bodies, no secrets, 7-day retention). A
  single `merge` job downloads them, deterministically merges
  (`scripts/merge_crawl_artifacts.py`, single writer), rebuilds
  the catalog, validates and search-smokes, and commits the index
  **only if every selected source succeeded**; on partial failure
  it persists merged `_state` health/strikes only (failed sources
  keep their prior snapshot — no destructive shrink), fails the
  run, and still dispatches Pages at most once (only after an
  actual push). Expected wall time is thus roughly the slowest
  single source instead of the sum of all sources. The weekly
  schedule (Mon 03:00 UTC), `concurrency` group and
  `workflow_dispatch` inputs (`sources`/`limit_pages`/
  `force_unpause`) are unchanged. Splitting a *single* large host's
  pages across runners is not implemented (BFS state is per-source
  serial); the matrix unit is the source/host group.

## Auto-discovery (S1: prospecting → trial → auto-promotion)

`scripts/prospect.py` implements the DESIGN §11.2 three layers
against `_state/candidates.json` (metadata only — no bodies,
snippets or HTML) and `config/frontiers.json` (small curated
seed list + trial/promotion settings). Published schema stays
**v2**: promoted sources are ordinary v2 allowlist entries, and
no record/catalog/`profile_id` changes. There are **no size
caps** — candidate counts, index size and promotions are never
gated on size; pruning is quality/rights/freshness only, and
trial (14 d) / quarantine (30 d) expiry is operational cleanup
(re-probing stays allowed).

- `discover` (offline by default): backfills the manual sources
  as `active` cards, adds frontier seeds and an optional
  operator seed list (`--seed-list`), and aggregates outbound-link
  evidence the crawl already persisted (per-run
  `external_outlinks`, manifest `allowlist_out` items, stored
  conditional links). **Every discovered public host is persisted
  as a candidate** (no category exclusion) and outbound-only
  hosts get a seed URL + path prefix inferred from their inbound
  links (`auto_candidate`), so new domains keep feeding the
  queue automatically. `--fetch-signals` additionally probes
  robots (fail-closed) + one seed page per candidate
  (meta/X-Robots-Tag, `max-snippet`, best-effort TDM headers,
  login/paywall markers, license links); `--fetch-discovery-docs`
  also probes same-host sitemap/`llms.txt`. A query-misses file
  contributes URLs only — query text is never read into a card.
- `trial --host H` (or `--all-eligible`): trials the next
  **batch** of the persisted queue (`--batch N`, default settings
  `trial_batch_size=5`; per-run operational bound, not a cap —
  remainder stays queued, quarantines/trials retry after expiry,
  paused/cooldown hosts are skipped). Capped (default 20, hard
  max 30 pages; ≥1 req/s/host), robots/meta/removals/PII enforced
  through the normal crawler, records kept **in memory only**
  (catalog/shards untouched). Quality = extractable/snippet/
  heading ratios, language, mosaic-budget impact (2400
  chars/24 sections per page, trial-only for now) and
  near-duplicates vs the index (exact `page_hash` or SimHash).
  `license_status=unknown` alone never quarantines (policy C).
- `promote` (**dry-run unless `--apply`**): qualifying trial
  cards (signals allow + quality thresholds + not expired +
  no removals match) become v2 allowlist entries with
  provenance/attribution carried over; everything else is
  reported with reason codes. `expire` recycles stale trials/
  quarantines; `demote` removes only auto-promoted sources on
  removals/new hard blocks.
- **Workflow (recurring)**: rides the merge job of `crawl.yml`.
  **Scheduled weekly runs always** discover → trial a bounded
  batch → promote qualifying sources (fresh outbound evidence
  from that run's own crawl), then a crawl-only follow-up
  dispatch publishes the newly promoted sources the same day.
  Manual dispatches opt in via `auto_discovery` or the individual
  `discover`/`trial_candidates`/`promote_candidates` inputs
  (all default false) and may override the batch with
  `trial_batch`. Auto-discovery failures are fail-safe (prospect
  changes reverted, crawl commit proceeds, warning reported);
  the crawl matrix itself is untouched. Trial output is never
  published directly.

Field reference: SCHEMA.md "S1 auto-discovery state".

## Takedown

See [`TAKEDOWN.md`](TAKEDOWN.md). Requests (removal or correction) go
through the public issue form
([`.github/ISSUE_TEMPLATE/takedown.yml`](.github/ISSUE_TEMPLATE/takedown.yml));
no personal contact details are required in public. Default remedy is
history rewrite (`removals.json` + `git filter-repo` / orphan
re-initialisation + force-push), not an ordinary delete commit.
Limits: we guarantee removal from the current published version and
best-effort history rewrite only — copies already fetched, cloned,
forked, or cached elsewhere cannot be recalled, and rightsholders may
file a GitHub DMCA directly, which can trigger repo-level action.
Issue-driven takedown is best-effort; global deletion is not promised.

## Limits & status

PoC/P1 caps: ≤70 fetched pages/source/run (50 for RFC; ≤280 attempts,
200 for RFC), ≤1 req/s/host (and any stricter `Crawl-delay`) — enforced
across parallel workers by the shared limiter, see above — 18 s
timeout, ≤2 MB page responses (robots.txt ≤500 KiB, sitemap ≤5 MB /
≤10 index children / ≤2,000 stored entries per run, llms.txt
≤500 KiB / ≤500 links), ≤5 manually-followed, robots-checked
redirects, BFS depth ≤4 by default (≤3/2 per profile), snippet
≤240 chars, record ≤4 KiB, shard files ≤25 MB target. A run's
fetched-page cap is unchanged, but the published snapshot is the
retention union across runs (see SCHEMA.md), so doc counts can grow
when discovery order changes — that is how P1's sitemap discovery
expanded coverage (below) without raising any per-run cap.

Status after P1 (schema-v2 migration by deterministic `build`, then
live crawls on 2026-12-31 — one full crawl per source, plus a second
incremental crawl for python/mdn/digital-agency/rfc exercising
conditional GET; Cloudflare's host sends no ETag/Last-Modified, so
its pages cannot be conditional-GET — verified by header probe and
zero stored validators): 9,137 section records, 0 failed pages in
the latest run of every source:

| source | pages | sections | gz | latest run: fetched / not_modified / failed |
|---|---|---|---|---|
| python | 139 | 1,129 | 220 KiB | 70 / 69 / 0 |
| mdn | 139 | 1,700 | 368 KiB | 70 / 3 / 0 |
| cloudflare | 115 | 1,950 | 352 KiB | 60 / 0 / 0 |
| digital-agency | 165 | 3,220 | 854 KiB | 60 / 60 / 0 |
| rfc | 100 | 1,138 | 208 KiB | 50 / 10 / 0 |

Before P1 (P0 snapshot): 4,241 sections / 312 pages. Sitemap
discovery found 7 entries for python (0 in-scope), 68,334 for MDN
(1,882 queued after the 2,000-entry cap; gzipped children), 9,516
for Cloudflare, 6,663 for digital-agency and 10,282 for RFC
(all truncated at the cap, counted in each manifest's `discovery`
block); llms.txt yielded 113 links for Cloudflare and 404/0 for
python/MDN. Repository tracked size is ~3.6 MB including the
~0.9 MB conditional-GET state file.

Rebuild is byte-identical (verified by hashing shards/catalog/
manifests across two `build` runs); `validate` passes with **zero
errors and zero warnings**. Local search eval (`search_eval.py`,
37 queries) holds at 30/37 ≈ 0.81: P1 search collapses results to
one section per page (a long page can no longer flood the top-5),
which offset the ranking dilution from the larger sitemap-grown
snapshot; remaining misses are coverage (e.g. no dedicated asyncio
page yet) not zero-hit queries. See `docs/DESIGN.md` §9/§10 for the
full acceptance gates and the P1 addendum. Code is MIT
([`LICENSE`](LICENSE)); index records follow each source's license
above.
